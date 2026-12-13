#!/usr/bin/env python

# LinuxVitals - System Monitoring and Control Application for Linux
# Copyright (c) 2024 Noel Ejemyr <noelejemyr@protonmail.com>
#
# LinuxVitals is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# LinuxVitals is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

import os
import pwd
import re
import signal
import subprocess
import time
import gi
from typing import Optional, Dict, List, Tuple, Any
from gi.repository import Gtk, GLib, GObject, Gio
from utils.app_icons import AppIconResolver

# Try to import psutil, but provide fallback if not available
try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False

class ProcessInfo:
    """Class to represent process information"""
    def __init__(self, pid, name, ppid=None, cpu_percent=0.0, memory_percent=0.0, 
                 memory_mb=0.0, status="", user="", cmdline="", icon=None):
        self.pid = pid
        self.name = name
        self.ppid = ppid
        self.cpu_percent = cpu_percent
        self.memory_percent = memory_percent
        self.memory_mb = memory_mb
        self.status = status
        self.user = user
        self.cmdline = cmdline
        self.icon = icon        # Gio.Icon, or None
        self.children = []  # List of child processes

def _read_small(path, size=4096):
    """Read a small /proc file with plain system calls: Python's buffered
    open() costs more than the read itself for files this small, and the
    process scan reads about a thousand of them per update"""
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.read(fd, size)
    finally:
        os.close(fd)


def _size_text(size_bytes):
    for unit, factor in (('GB', 1024 ** 3), ('MB', 1024 ** 2), ('KB', 1024)):
        if size_bytes >= factor:
            return f"{size_bytes / factor:.1f} {unit}"
    return f"{size_bytes} B"


class ProcessManagerConfig:
    DEFAULT_UPDATE_INTERVAL = 2.0
    MIN_UPDATE_INTERVAL = 0.1
    MAX_UPDATE_INTERVAL = 20.0
    MAX_PROCESSES_DISPLAY = 1000
    BYTES_TO_MB = 1024 * 1024

class ProcessManager:
    ICON_COLUMN = 7   # tree store column of the process icon
    def __init__(self, logger, config_manager=None, privileged_actions=None, widget_factory=None):
        self.logger = logger
        self.config_manager = config_manager
        self.privileged_actions = privileged_actions
        self.widget_factory = widget_factory
        self.processes = {}  # Dict of PID -> ProcessInfo
        self.process_tree = []  # Root processes (no parent or parent not found)
        
        # GUI components
        self.process_tree_view = None
        self.process_store = None
        self.process_selection = None
        self._row_cache = {}  # PID -> values last written to its row
        self._icon_resolver = None  # AppIconResolver, made with the tree view

        # Context menu and selection tracking
        self.context_menu = None
        self.selected_pid = None
        self.selected_process_pid = None  # For compatibility with main.py
        
        # Update interval configuration
        if config_manager:
            self.update_interval = float(config_manager.get_setting("Settings", "update_interval", str(ProcessManagerConfig.DEFAULT_UPDATE_INTERVAL)))
        else:
            self.update_interval = ProcessManagerConfig.DEFAULT_UPDATE_INTERVAL
        
        # Process scanning state (see scan_processes_proc)
        self.prev_proc_times = {}  # PID -> (start time, CPU ticks, {thread: ns}, time read)
        self.last_cpu_update = 0   # time.monotonic() of the last scan
        self._static_info = {}     # PID -> (start time, comm, name, cmdline, user)
        self._user_names = {}      # UID -> user name
        self.clock_ticks_per_second = os.sysconf('SC_CLK_TCK')
        self.page_size = os.sysconf('SC_PAGE_SIZE')
        self.total_memory_bytes = self._read_total_memory_bytes()

    def initialize_cpu_tracking(self):
        """Take a first CPU time sample, so the first update shows real values"""
        try:
            self.scan_processes()
            self.logger.info("CPU tracking initialized")
        except Exception as e:
            self.logger.error(f"Error initializing CPU tracking: {e}")

    def scan_processes(self) -> Dict[int, ProcessInfo]:
        """Scan all running processes and return process information"""
        try:
            return self.scan_processes_proc()
        except Exception as e:
            self.logger.error(f"Error scanning processes: {e}", exc_info=True)
            return {}

    def scan_processes_proc(self) -> Dict[int, ProcessInfo]:
        """Scan processes with one read of /proc/<pid>/stat per process.

        That one file has everything that changes from update to update:
        name, state, parent, CPU time and resident memory. The command line
        and user don't change while a process runs, so they're read once per
        process (again only after an exec changes its name). This is about
        ten times cheaper than asking psutil for the same fields.

        CPU usage comes from the scheduler's exact run time (see
        _cpu_seconds), not only from the 10 ms ticks in that file.
        """
        now = time.monotonic()
        ticks_per_sec = self.clock_ticks_per_second
        cpu_count = self._online_cpu_count()   # 100 % = every CPU thread busy
        prev_times = self.prev_proc_times
        prev_static = self._static_info
        icons = self._app_icons()
        cpu_times = {}
        static_info = {}
        processes = {}

        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                data = _read_small(f'/proc/{entry}/stat')
                # The name is in parentheses and may itself contain spaces or ')'
                lp, rp = data.find(b'('), data.rfind(b')')
                comm = data[lp + 1:rp].decode(errors='replace')
                fields = data[rp + 2:].split()
                state = fields[0].decode()
                ppid = int(fields[1])
                ticks = int(fields[11]) + int(fields[12])    # utime + stime
                num_threads = int(fields[17])
                start_time = int(fields[19])
                rss_pages = int(fields[21])
            except (OSError, IndexError, ValueError):
                continue   # exited meanwhile, or unreadable

            # Static info, keyed by start time so a reused PID is noticed
            # (the icon is looked up again after an icon theme change)
            info = prev_static.get(pid)
            if info is None or info[0] != start_time or info[1] != comm:
                name, cmdline, user, args = self._read_static_process_info(pid, comm)
                info = (start_time, comm, name, cmdline, user, args, None, -1)
            if icons and info[7] != icons.generation:
                try:
                    key = icons.icon_key(pid, comm, info[2], info[5], ppid)
                except Exception as e:
                    self.logger.debug(f"No icon for process {pid}: {e}")
                    key = None
                # until the package database is read, look again next time
                info = info[:6] + (icons.icon(key), icons.generation if icons.ready else -1)
            static_info[pid] = info

            # CPU % of the whole CPU (all its threads) since this process was last read
            threads = self._thread_run_times(entry, num_threads)
            read_at = time.monotonic()
            cpu_percent = 0.0
            prev = prev_times.get(pid)
            if prev is not None and prev[0] == start_time and read_at > prev[3]:
                cpu_percent = self._cpu_seconds(ticks - prev[1], threads, prev[2],
                                                ticks_per_sec) / (read_at - prev[3]) / cpu_count * 100.0
            cpu_times[pid] = (start_time, ticks, threads, read_at)

            rss_bytes = rss_pages * self.page_size
            processes[pid] = ProcessInfo(
                pid=pid,
                name=info[2],
                ppid=ppid,
                cpu_percent=round(cpu_percent, 2),
                memory_percent=rss_bytes / self.total_memory_bytes * 100.0,
                memory_mb=rss_bytes / ProcessManagerConfig.BYTES_TO_MB,
                status=self._format_process_status(state),
                user=info[4],
                cmdline=info[3],
                icon=info[6],
            )

        self.prev_proc_times = cpu_times
        self._static_info = static_info
        self.last_cpu_update = now
        self._add_kernel_memory(processes, icons)
        return processes

    @staticmethod
    def _online_cpu_count():
        """CPU threads online now (they can be switched off and on), e.g. "0-11" -> 12"""
        try:
            count = 0
            for part in _read_small('/sys/devices/system/cpu/online', 256).decode().strip().split(','):
                low, _, high = part.partition('-')
                count += int(high or low) - int(low) + 1
            return max(1, count)
        except (OSError, ValueError):
            return os.cpu_count() or 1

    @staticmethod
    def _thread_run_times(entry, num_threads):
        """{thread id: nanoseconds run} of a process, from the scheduler
        (schedstat: exact, unlike the 10 ms ticks of /proc/<pid>/stat;
        readable by any user). One file for a single-threaded process,
        one per thread otherwise. None if the kernel doesn't provide it."""
        try:
            if num_threads <= 1:
                return {entry: int(_read_small(f'/proc/{entry}/schedstat', 256).split()[0])}
            threads = {}
            for tid in os.listdir(f'/proc/{entry}/task'):
                try:
                    threads[tid] = int(_read_small(f'/proc/{entry}/task/{tid}/schedstat', 256).split()[0])
                except (OSError, IndexError, ValueError):
                    pass   # the thread ended meanwhile
            return threads
        except (OSError, IndexError, ValueError):
            return None

    @staticmethod
    def _cpu_seconds(tick_delta, threads, prev_threads, ticks_per_sec):
        """CPU time a process used since the last scan.

        The exact run time of the threads it has now: what each ran since
        the last scan (all of it, for a thread started since). A thread
        that ended in between takes its run time with it; the tick count
        still includes it, so when the ticks show clearly more (over two
        ticks), they're used instead."""
        tick_seconds = max(0, tick_delta) / ticks_per_sec
        if threads is None or prev_threads is None:
            return tick_seconds
        run_ns = sum(max(0, ns - prev_threads.get(tid, 0)) for tid, ns in threads.items())
        run_seconds = run_ns / 1e9
        if tick_seconds - run_seconds > 2 / ticks_per_sec:
            return tick_seconds
        return run_seconds

    # Kernel memory: kernel threads have no memory of their own (their
    # /proc/<pid>/stat shows 0), the kernel's memory belongs to it as a whole.
    # /proc/meminfo has it, readable by any user (the same as free and top).
    KERNEL_PID = 2   # kthreadd, the parent of all kernel threads
    KERNEL_MEMINFO_FIELDS = ('Slab', 'KernelStack', 'PageTables', 'SecPageTables',
                             'VmallocUsed', 'Percpu')
    PSEUDO_PID_BASE = -1000   # rows that aren't processes have PIDs below 0

    def _add_kernel_memory(self, processes, icons):
        """Show the kernel's memory on its row, and each active zram device
        (compressed RAM disk or swap) as a row under it"""
        kernel = processes.get(self.KERNEL_PID)
        if kernel is None:
            return
        try:
            with open('/proc/meminfo') as f:
                meminfo = {line.split(':')[0]: int(line.split()[1]) for line in f}
            kernel_bytes = sum(meminfo.get(k, 0) for k in self.KERNEL_MEMINFO_FIELDS) * 1024
            kernel.memory_mb = kernel_bytes / ProcessManagerConfig.BYTES_TO_MB
            kernel.memory_percent = kernel_bytes / self.total_memory_bytes * 100.0
        except (OSError, ValueError, IndexError):
            pass
        for device in self._zram_devices():
            processes[device.pid] = device
            if icons and device.icon is None:
                device.icon = icons.icon(self._zram_icon_key(icons))

    @staticmethod
    def _zram_icon_key(icons):
        for name in ('media-memory', 'drive-harddisk-solidstate', 'drive-harddisk'):
            if icons.theme.has_icon(name):
                return 'theme:' + name
        return None

    def _zram_devices(self):
        """ProcessInfo rows for the zram devices in use (mounted or swap),
        from /sys/block/zram*/mm_stat (any user can read it)"""
        uses = {}
        try:
            with open('/proc/mounts') as f:
                for line in f:
                    source, target = line.split()[:2]
                    if source.startswith('/dev/zram'):
                        uses.setdefault(source[5:], []).append(f"mounted at {target}")
            with open('/proc/swaps') as f:
                for line in f.readlines()[1:]:
                    if line.startswith('/dev/zram'):
                        uses.setdefault(line.split()[0][5:], []).append("swap")
        except OSError:
            pass
        devices = []
        for name in sorted(uses):
            try:
                with open(f'/sys/block/{name}/mm_stat') as f:
                    stat = [int(x) for x in f.read().split()]
                with open(f'/sys/block/{name}/comp_algorithm') as f:
                    algorithm = re.search(r'\[(\S+)\]', f.read())
                number = int(name[4:])
            except (OSError, ValueError, IndexError):
                continue
            stored, compressed, used = stat[0], stat[1], stat[2]
            ratio = f", {stored / compressed:.1f}:1" if compressed and stored >= 1024 ** 2 else ""
            what = (f"{', '.join(uses[name])}: {_size_text(stored)} stored in {_size_text(used)} of RAM"
                    f" ({algorithm.group(1) if algorithm else 'compressed'}{ratio})")
            devices.append(ProcessInfo(
                pid=self.PSEUDO_PID_BASE - number, name=name, ppid=self.KERNEL_PID,
                memory_mb=used / ProcessManagerConfig.BYTES_TO_MB,
                memory_percent=used / self.total_memory_bytes * 100.0,
                status="Swap" if uses[name] == ["swap"] else "Mounted",
                user="root", cmdline=what))
        return devices

    def _app_icons(self):
        """The process icon lookup, once the tree view exists (it needs GTK)"""
        if self._icon_resolver is None and self.process_store is not None:
            try:
                self._icon_resolver = AppIconResolver()
            except Exception as e:
                self.logger.warning(f"Process icons unavailable: {e}")
                self._icon_resolver = False
        return self._icon_resolver or None

    def _read_static_process_info(self, pid: int, comm: str) -> Tuple[str, str, str, list]:
        """(name, command line, user, arguments) of a process"""
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                args = [a.decode(errors='replace') for a in f.read().split(b'\0') if a]
        except OSError:
            args = []
        # The kernel cuts the name to 15 characters; use the program's file
        # name instead when it starts with the cut name (as psutil does)
        name = comm
        if len(comm) >= 15 and args:
            exe = os.path.basename(args[0])
            if exe.startswith(comm):
                name = exe
        try:
            uid = os.stat(f'/proc/{pid}').st_uid
        except OSError:
            uid = None
        return name, ' '.join(args) or name, self._user_name(uid), args

    def _user_name(self, uid: Optional[int]) -> str:
        if uid is None:
            return "unknown"
        name = self._user_names.get(uid)
        if name is None:
            try:
                name = pwd.getpwuid(uid).pw_name
            except KeyError:
                name = str(uid)
            self._user_names[uid] = name
        return name

    @staticmethod
    def _read_total_memory_bytes() -> int:
        try:
            with open('/proc/meminfo', 'r') as f:
                for line in f:
                    if line.startswith('MemTotal:'):
                        return int(line.split()[1]) * 1024
        except (OSError, ValueError, IndexError):
            pass
        return 1024 ** 3  # 1 GB fallback

    def _format_process_status(self, status: str) -> str:
        """Convert process status code to readable format"""
        # Map Linux process states to readable names
        status_map = {
            'R': 'Running',
            'S': 'Sleeping', 
            'D': 'Disk Sleep',
            'T': 'Stopped',
            't': 'Tracing Stop',
            'Z': 'Zombie',
            'X': 'Dead',
            'x': 'Dead',
            'K': 'Wakekill',
            'W': 'Waking',
            'P': 'Parked',
            'I': 'Idle',
            'running': 'Running',
            'sleeping': 'Sleeping',
            'disk-sleep': 'Disk Sleep', 
            'stopped': 'Stopped',
            'tracing-stop': 'Tracing Stop',
            'zombie': 'Zombie',
            'dead': 'Dead',
            'wake-kill': 'Wakekill',
            'waking': 'Waking',
            'parked': 'Parked',
            'idle': 'Idle'
        }
        
        # Handle status with additional info (like "S (sleeping)")
        if '(' in status:
            status = status.split('(')[0].strip()
        
        return status_map.get(status, status.capitalize() if status else 'Unknown')

    def build_process_tree(self, processes: Dict[int, ProcessInfo]) -> List[ProcessInfo]:
        """Build a hierarchical process tree from flat process list"""
        try:
            # First, clear any previous children
            for pid, proc in processes.items():
                proc.children = []

            # Link children to their parents
            for pid, proc in processes.items():
                if proc.ppid and proc.ppid in processes:
                    parent = processes[proc.ppid]
                    parent.children.append(proc)

            # Find root processes (processes with no parent or parent not in our list)
            root_processes = []
            for pid, proc in processes.items():
                if not proc.ppid or proc.ppid not in processes:
                    root_processes.append(proc)

            # Sort root processes by name
            root_processes.sort(key=lambda p: p.name.lower())

            # Sort all children by name recursively
            self._sort_children_recursively(root_processes)

            # DON'T calculate cumulative usage - each process shows only its own CPU

            return root_processes

        except Exception as e:
            self.logger.error(f"Error building process tree: {e}")
            return []

    def _sort_children_recursively(self, processes: List[ProcessInfo]):
        """Recursively sort children by name (zram devices first, under the kernel)"""
        for proc in processes:
            if proc.children:
                proc.children.sort(key=lambda p: (p.pid > 0, p.name.lower()))
                self._sort_children_recursively(proc.children)

    def _calculate_cumulative_usage(self, processes: List):
        """Calculate cumulative CPU and memory usage for process trees"""
        try:
            for process in processes:
                self._calculate_process_cumulative_usage(process)
        except Exception as e:
            self.logger.error(f"Error calculating cumulative usage: {e}")

    def _calculate_process_cumulative_usage(self, process):
        """Recursively calculate cumulative CPU and memory usage for a process and its children"""
        try:
            # Store the process's own usage (before adding children)
            own_cpu = process.cpu_percent
            own_memory = process.memory_mb
            
            # Initialize totals with own usage
            total_cpu = own_cpu
            total_memory = own_memory
            
            # Add usage from all direct children (recursively)
            for child in process.children:
                # First calculate cumulative usage for the child
                self._calculate_process_cumulative_usage(child)
                
                # Then add the child's cumulative usage to this process
                total_cpu += child.cpu_percent
                total_memory += child.memory_mb
            
            # Update the process with cumulative values
            process.cpu_percent = round(total_cpu, 2)
            process.memory_mb = round(total_memory, 1)
            
            
        except Exception as e:
            self.logger.error(f"Error calculating cumulative usage for process {process.pid}: {e}")

    def update_processes(self):
        """Update the process list and tree structure"""
        try:
            # After a long pause (the tab was hidden) the CPU usage would be an
            # average over the whole pause: show a fresh one shortly after
            stale = (self.last_cpu_update and
                     time.monotonic() - self.last_cpu_update > 2 * self.update_interval + 1)

            # Scan current processes
            new_processes = self.scan_processes()
            
            # Build process tree
            self.process_tree = self.build_process_tree(new_processes)
            self.processes = new_processes
            
            # Update GUI if available
            if self.process_store:
                self.update_process_tree_view()

            if stale:
                GLib.timeout_add(500, lambda: self.update_processes() and False)

        except Exception as e:
            self.logger.error(f"Error updating processes: {e}")

    def create_process_tree_view(self) -> Gtk.TreeView:
        """Create the process tree view widget"""
        try:
            # Create tree store (PID, Name, CPU%, Memory MB, Status, User, Command Line, Icon)
            self.process_store = self.widget_factory.create_tree_store([int, str, str, str, str, str, str, Gio.Icon])

            # Create tree view
            self.process_tree_view = self.widget_factory.create_tree_view(model=self.process_store)
            self.process_tree_view.set_headers_visible(True)
            self.process_tree_view.set_enable_tree_lines(True)

            # Create columns
            columns = [
                ("PID", 0, 60),
                ("Process Name", 1, 200),
                ("CPU %", 2, 80),
                ("Memory (MB)", 3, 100),
                ("Status", 4, 80),
                ("User", 5, 100),
                ("Command Line", 6, 300)
            ]

            for title, column_id, width in columns:
                renderer = self.widget_factory.create_cell_renderer_text()
                if column_id == 1:
                    # The process's icon in front of its name
                    column = Gtk.TreeViewColumn(title)
                    icon_renderer = Gtk.CellRendererPixbuf()
                    icon_renderer.set_padding(2, 0)
                    column.pack_start(icon_renderer, False)
                    column.add_attribute(icon_renderer, "gicon", ProcessManager.ICON_COLUMN)
                    column.pack_start(renderer, True)
                    column.add_attribute(renderer, "text", column_id)
                else:
                    column = self.widget_factory.create_tree_view_column(title, renderer, text_column=column_id)
                if column_id == 0:
                    # rows that aren't processes (zram devices) have no PID to show
                    column.set_cell_data_func(renderer, lambda col, cell, model, it, _d:
                                              cell.set_property('text', str(model.get_value(it, 0))
                                                                if model.get_value(it, 0) > 0 else ''))
                column.set_resizable(True)
                column.set_min_width(width)
                if column_id in [2, 3]:  # CPU and Memory columns
                    column.set_alignment(1.0)  # Right align numbers
                    renderer.set_property("xalign", 1.0)
                self.process_tree_view.append_column(column)
            
            # Set up selection
            self.process_selection = self.process_tree_view.get_selection()

            # Track expanded rows by PID as the user opens and closes them
            self._expanded_pids = set()
            self._initial_expand_done = False
            self.process_tree_view.connect("row-expanded", self._on_row_expanded)
            self.process_tree_view.connect("row-collapsed", self._on_row_collapsed)
            self.process_selection.set_mode(Gtk.SelectionMode.SINGLE)
            
            # Store reference to callback for later connection
            self.selection_changed_callback = None
            
            # Note: Context menu now handled by selection-based menu bar in main UI
            
            return self.process_tree_view
            
        except Exception as e:
            self.logger.error(f"Error creating process tree view: {e}")
            return None

    def set_selection_changed_callback(self, callback):
        """Set the callback for selection changes"""
        try:
            if self.process_selection and callback:
                self.selection_changed_callback = callback
                self.process_selection.connect("changed", callback)
        except Exception as e:
            self.logger.error(f"Error setting selection callback: {e}")

    def update_process_tree_view(self):
        """Update the process tree view with current process data"""
        try:
            if not self.process_store:
                return

            selected_pid = self._save_selection_state()
            structure_changed = self._update_tree_store_without_flashing()

            # Rows only get added or removed when processes start, exit or
            # are re-parented. New rows start collapsed and a moved row loses
            # its expansion and selection, so restore those then (and only then)
            if structure_changed:
                self._restore_expansion_state()
                self._restore_selection_state(selected_pid)

        except Exception as e:
            self.logger.error(f"Error updating process tree view: {e}")

    def _on_row_expanded(self, tree_view, tree_iter, path):
        self._expanded_pids.add(self.process_store.get_value(tree_iter, 0))

    def _on_row_collapsed(self, tree_view, tree_iter, path):
        self._expanded_pids.discard(self.process_store.get_value(tree_iter, 0))

    def _restore_expansion_state(self):
        """Expand the rows of expanded processes; on the first fill, all roots"""
        try:
            if not self.process_tree_view:
                return
            tree_view = self.process_tree_view
            first_fill = not self._initial_expand_done
            self._expanded_pids &= set(self.processes)   # forget exited processes
            to_expand = []

            def visit(model, path, tree_iter, _data):
                if first_fill:
                    # Expand the root processes, except the kernel threads
                    if model.iter_parent(tree_iter) is None and model.get_value(tree_iter, 1) != "kthreadd":
                        to_expand.append(path.copy())
                elif model.get_value(tree_iter, 0) in self._expanded_pids and not tree_view.row_expanded(path):
                    to_expand.append(path.copy())
                return False

            self.process_store.foreach(visit, None)
            # foreach lists parents before children, so parents open first
            for path in to_expand:
                tree_view.expand_row(path, False)
            if first_fill and self.process_store.iter_n_children(None) > 0:
                self._initial_expand_done = True

        except Exception as e:
            self.logger.error(f"Error restoring expansion state: {e}")

    def _save_selection_state(self):
        """Save the currently selected process PID"""
        try:
            if not self.process_selection:
                return None
            
            model, tree_iter = self.process_selection.get_selected()
            if tree_iter:
                return model.get_value(tree_iter, 0)  # Return PID
            return None
        except Exception as e:
            self.logger.error(f"Error saving selection state: {e}") 
            return None
    
    def _restore_selection_state(self, selected_pid):
        """Select the process again if its row was replaced (without scrolling)"""
        try:
            if not selected_pid or not self.process_tree_view or not self.process_selection:
                return
            if self._save_selection_state() == selected_pid:
                return  # still selected

            def find_and_select(model, path, iter, data):
                if model.get_value(iter, 0) == selected_pid:
                    self.process_selection.select_iter(iter)
                    return True  # Stop iteration
                return False

            self.process_store.foreach(find_and_select, None)

        except Exception as e:
            self.logger.error(f"Error restoring selection state: {e}")

    def _flatten_process_tree(self, process_list, result_dict, parent_pid=None):
        """Flatten the process tree into a PID -> ProcessInfo mapping (parents before children)"""
        for process_info in process_list:
            result_dict[process_info.pid] = process_info
            if process_info.children:
                self._flatten_process_tree(process_info.children, result_dict, process_info.pid)

    @staticmethod
    def _row_values(process_info):
        """Tree store row for a process: PID, Name, CPU %, Memory MB, Status, User, Command Line"""
        cmdline = process_info.cmdline
        if len(cmdline) > 100:
            cmdline = cmdline[:100] + "..."
        return [
            process_info.pid,
            process_info.name,
            f"{process_info.cpu_percent:.2f}",
            f"{process_info.memory_mb:.1f}",
            process_info.status,
            process_info.user,
            cmdline,
            process_info.icon,
        ]

    def _update_process_row(self, tree_iter, process_info):
        """Update a single process row in the tree store, if its values changed.

        Every set() makes the tree view re-measure and redraw that row, and
        most rows (sleeping processes) don't change between updates."""
        try:
            values = self._row_values(process_info)
            if self._row_cache.get(process_info.pid) != values:
                self.process_store.set(tree_iter, list(range(len(values))), values)
                self._row_cache[process_info.pid] = values
        except Exception as e:
            self.logger.error(f"Error updating process row: {e}")
    
    def _fallback_to_full_rebuild(self):
        """Fallback to the original clear-and-rebuild method"""
        try:
            # Clear existing data
            self.process_store.clear()
            self._row_cache.clear()
            
            # Add processes to tree store
            self._add_processes_to_store(None, self.process_tree)
            
        except Exception as e:
            self.logger.error(f"Error in fallback rebuild: {e}")

    def _update_tree_store_without_flashing(self):
        """Bring the tree store in line with self.process_tree without clearing it.

        Rows are tracked as Gtk.TreeRowReference, never as saved TreeIters:
        removing a row from a Gtk.TreeStore also removes its whole subtree,
        and using an iter that pointed into that subtree makes GTK free
        invalid memory and abort the application. A row reference instead
        reports itself invalid once its row is gone.

        Returns True if rows were added or removed.
        """
        store = self.process_store
        structure_changed = False
        try:
            current = {}
            self._flatten_process_tree(self.process_tree, current)

            def expected_parent(proc):
                # Same rule as build_process_tree(): a process whose parent
                # isn't listed is a root
                return proc.ppid if proc.ppid and proc.ppid in current else None

            def collect_rows():
                rows = []
                def collect(model, path, tree_iter, _data):
                    rows.append((model.get_value(tree_iter, 0),
                                 Gtk.TreeRowReference.new(model, path)))
                    return False
                store.foreach(collect, None)
                return rows

            def iter_of(ref):
                if ref is None or not ref.valid():
                    return None
                return store.get_iter(ref.get_path())

            # Pass 1: remove rows of exited processes, rows sitting under the
            # wrong parent (the process was re-parented) and duplicate rows.
            # Each removal takes the row's subtree with it; rows that went
            # that way come back as invalid references and are skipped here.
            seen = set()
            for pid, ref in collect_rows():
                tree_iter = iter_of(ref)
                if tree_iter is None:
                    continue
                proc = current.get(pid)
                if proc is not None and pid not in seen:
                    parent_iter = store.iter_parent(tree_iter)
                    parent_pid = store.get_value(parent_iter, 0) if parent_iter else None
                    if parent_pid == expected_parent(proc):
                        seen.add(pid)
                        continue
                store.remove(tree_iter)
                structure_changed = True

            # Pass 2: update the rows that are left and add the missing ones
            # (new processes, and live descendants of removed rows). current
            # lists parents before children, so a parent row always exists
            # by the time its children are added.
            refs = dict(collect_rows())
            for pid, proc in current.items():
                tree_iter = iter_of(refs.get(pid))
                if tree_iter is not None:
                    self._update_process_row(tree_iter, proc)
                    continue
                parent_iter = iter_of(refs.get(expected_parent(proc)))
                values = self._row_values(proc)
                new_iter = store.append(parent_iter, values)
                self._row_cache[pid] = values
                refs[pid] = Gtk.TreeRowReference.new(store, store.get_path(new_iter))
                structure_changed = True

            if structure_changed:
                # Forget the cached rows of exited processes
                self._row_cache = {pid: v for pid, v in self._row_cache.items() if pid in current}

        except Exception as e:
            self.logger.error(f"Error updating process tree store: {e}")
            self._fallback_to_full_rebuild()
            structure_changed = True
        return structure_changed

    def _add_processes_to_store(self, parent_iter, processes):
        """Recursively add processes to the tree store"""
        try:
            for proc in processes:
                # Add process to store
                values = self._row_values(proc)
                iter = self.process_store.append(parent_iter, values)
                self._row_cache[proc.pid] = values

                # Add children recursively
                if proc.children:
                    self._add_processes_to_store(iter, proc.children)

        except Exception as e:
            self.logger.error(f"Error adding processes to store: {e}")

    # Old context menu methods removed - now using selection-based menu bar in main UI

    def end_process(self, pid, sig):
        """End a process with the specified signal"""
        try:
            self.logger.info(f"end_process called: pid={pid}, signal={sig}")
            
            # Get process info
            if pid not in self.processes:
                self.logger.error(f"Process {pid} not found")
                return
            
            proc_info = self.processes[pid]
            signal_names = {
                signal.SIGTERM: "terminate",
                signal.SIGKILL: "force kill",
                signal.SIGSTOP: "pause",
                signal.SIGCONT: "resume"
            }
            signal_name = signal_names.get(sig, f"send signal {sig} to")
            
            self.logger.info(f"Showing confirmation dialog for {proc_info.name} (user: {proc_info.user})")
            
            # Show confirmation dialog
            self.show_kill_confirmation_dialog(pid, proc_info.name, signal_name, sig)
            
        except Exception as e:
            self.logger.error(f"Error ending process {pid}: {e}")

    def show_kill_confirmation_dialog(self, pid, process_name, signal_name, sig):
        """Show confirmation dialog before killing process"""
        try:
            # For now, execute directly since dialog interaction has issues in GTK4
            # TODO: Fix dialog interaction in GTK4 when time permits
            self.logger.info(f"Executing {signal_name} on {process_name} (PID: {pid}) - dialog interaction disabled in GTK4")
            self.kill_process_confirmed(pid, sig)
            return
            # Get main window as parent if available
            main_window = None
            if hasattr(self, 'main_window'):
                main_window = self.main_window
            elif hasattr(self, 'widget_factory') and hasattr(self.widget_factory, 'main_window'):
                main_window = self.widget_factory.main_window
            
            dialog = self.widget_factory.create_message_dialog(
                transient_for=main_window,
                flags=0,
                message_type=Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.YES_NO,
                text=f"End Process?",
                secondary_text=(
                    f"Are you sure you want to {signal_name} process '{process_name}' (PID: {pid})?\n\n"
                    f"This action cannot be undone and may cause data loss."
                )
            )
            
            if not dialog:
                self.logger.error("Failed to create confirmation dialog")
                # Fallback: Execute without confirmation
                self.logger.info("Executing process action without confirmation as fallback")
                self.kill_process_confirmed(pid, sig)
                return
            
            self.logger.info(f"Dialog created successfully for PID {pid}")
            
            def on_dialog_response(dialog, response):
                self.logger.info(f"Dialog response received: {response}")
                if response == Gtk.ResponseType.YES:
                    self.logger.info(f"User confirmed kill for PID {pid}")
                    self.kill_process_confirmed(pid, sig)
                else:
                    self.logger.info(f"User cancelled kill for PID {pid}")
                dialog.destroy()
            
            # Add a timeout as fallback in case dialog doesn't work
            def dialog_timeout():
                self.logger.warning(f"Dialog timeout for PID {pid} - executing without confirmation")
                dialog.destroy()
                self.kill_process_confirmed(pid, sig)
                return False  # Don't repeat timeout
            
            dialog.connect("response", on_dialog_response)
            self.logger.info(f"Presenting dialog for PID {pid}")
            dialog.present()
            self.logger.info(f"Dialog.present() called for PID {pid}")
            
            # Set 10 second timeout as fallback
            GLib.timeout_add(10000, dialog_timeout)
            
        except Exception as e:
            self.logger.error(f"Error showing kill confirmation dialog: {e}")

    def kill_process_confirmed(self, pid, sig):
        """Actually kill the process after confirmation"""
        try:
            self.logger.info(f"kill_process_confirmed called: pid={pid}, signal={sig}")

            # Check if process still exists
            if pid not in self.processes:
                self.logger.warning(f"Process {pid} no longer exists in our process list")
                # Still try to kill it in case it exists but wasn't scanned yet
            else:
                # Check if process is already a zombie
                proc_info = self.processes[pid]
                if proc_info.status == "Zombie":
                    self.logger.info(f"Process {pid} is already a zombie (defunct) - cannot kill")
                    self._show_error_dialog("Cannot Kill Zombie Process",
                        f"Process '{proc_info.name}' (PID: {pid}) is already dead and waiting for its parent to clean it up.\n\n"
                        f"Zombie processes cannot be killed - they will disappear when the parent process reaps them.")
                    return

            self.logger.info(f"About to attempt process kill with signal {sig}")
            self.logger.info(f"PSUTIL_AVAILABLE: {PSUTIL_AVAILABLE}")
            
            if PSUTIL_AVAILABLE:
                # Try using psutil first
                try:
                    proc = psutil.Process(pid)
                    proc_status = proc.status()
                    self.logger.info(f"Using psutil to kill process {pid}, current status: {proc_status}")

                    if proc_status == psutil.STATUS_ZOMBIE:
                        self.logger.warning(f"Process {pid} is a zombie - already dead")
                        self._show_error_dialog("Process Already Dead",
                            f"Process {pid} is a zombie (already terminated). It cannot be killed again.\n\n"
                            f"The process will disappear when its parent cleans it up.")
                        return

                    if sig == signal.SIGKILL:
                        proc.kill()
                    else:
                        proc.terminate()
                    self.logger.info(f"Successfully sent signal {sig} to process {pid}")
                except psutil.NoSuchProcess:
                    self.logger.warning(f"Process {pid} no longer exists")
                except psutil.AccessDenied as e:
                    self.logger.info(f"Access denied for process {pid}, trying pkexec: {e}")
                    # Try with pkexec
                    self.kill_process_with_pkexec(pid, sig)
                    return  # Don't refresh process list here, pkexec will handle it
                except Exception as e:
                    self.logger.error(f"Unexpected error with psutil: {e}")
                    # Try with pkexec as fallback
                    self.kill_process_with_pkexec(pid, sig)
                    return
            else:
                # Use OS kill when psutil not available
                try:
                    signal_name = {
                        signal.SIGTERM: "SIGTERM(15)",
                        signal.SIGKILL: "SIGKILL(9)", 
                        signal.SIGSTOP: "SIGSTOP(19)",
                        signal.SIGCONT: "SIGCONT(18)"
                    }.get(sig, f"SIG{sig}")
                    
                    self.logger.info(f"Using os.kill to send {signal_name} to process {pid}")
                    os.kill(pid, sig)
                    self.logger.info(f"os.kill SUCCESS: sent {signal_name} to process {pid}")
                    
                    # Show success notification with process info
                    action_name = {
                        signal.SIGTERM: "terminated",
                        signal.SIGKILL: "killed", 
                        signal.SIGSTOP: "stopped",
                        signal.SIGCONT: "continued"
                    }.get(sig, f"sent signal {sig} to")
                    
                    proc_info = self.processes.get(pid)
                    proc_name = proc_info.name if proc_info else f"PID {pid}"
                    self._show_success_notification(f"Process '{proc_name}' successfully {action_name}")
                    
                except OSError as e:
                    self.logger.info(f"os.kill failed for process {pid}: errno={e.errno}, strerror='{e.strerror}', error={e}")
                    if e.errno == 1:  # Operation not permitted
                        self.logger.info(f"Permission denied, trying pkexec for process {pid}")
                        self.kill_process_with_pkexec(pid, sig)
                        return  # Don't refresh process list here, pkexec will handle it
                    elif e.errno == 3:  # No such process
                        self.logger.warning(f"Process {pid} no longer exists (ESRCH)")
                    else:
                        self.logger.error(f"Unexpected os.kill error for process {pid}: errno={e.errno}, {e}")
                except Exception as e:
                    self.logger.error(f"Unexpected exception in os.kill for process {pid}: {e}")
            
            # Refresh process list immediately after a brief delay to allow the process to terminate
            self.logger.info("Scheduling immediate process list refresh in 500ms")
            def refresh_callback():
                try:
                    self.logger.info("Executing scheduled process refresh after kill")
                    self.update_processes()
                    self.logger.info("Process refresh completed successfully")
                except Exception as e:
                    self.logger.error(f"Error during scheduled process refresh: {e}", exc_info=True)
                return False  # Don't repeat
            GLib.timeout_add(500, refresh_callback)  # 500ms delay for process to fully terminate
            
        except Exception as e:
            self.logger.error(f"Error killing process {pid}: {e}")

    def kill_process_with_pkexec(self, pid, sig):
        """Kill process using pkexec when access is denied"""
        try:
            self.logger.info(f"kill_process_with_pkexec called: pid={pid}, signal={sig}")
            
            if not self.privileged_actions:
                self.logger.error("Privileged actions not available")
                self._show_error_dialog("Error", "Privileged actions not available")
                return
            
            # Get process info for user confirmation
            proc_info = self.processes.get(pid)
            if not proc_info:
                self.logger.error(f"Process {pid} not found")
                return
            
            self.logger.info(f"Showing pkexec confirmation for {proc_info.name} (user: {proc_info.user})")
            
            # Show confirmation dialog first
            self._show_pkexec_confirmation_dialog(pid, sig, proc_info)
                
        except Exception as e:
            self.logger.error(f"Error killing process {pid} with pkexec: {e}")
    
    def _show_pkexec_confirmation_dialog(self, pid, sig, proc_info):
        """Show confirmation dialog before using pkexec"""
        try:
            signal_name = {
                signal.SIGTERM: "terminate",
                signal.SIGKILL: "force kill", 
                signal.SIGSTOP: "pause",
                signal.SIGCONT: "resume"
            }.get(sig, f"send signal {sig} to")
            
            dialog = self.widget_factory.create_message_dialog(
                transient_for=self.widget_factory.main_window,
                flags=0,
                message_type=Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.YES_NO,
                text="Administrative Privileges Required",
                secondary_text=(
                    f"To {signal_name} process '{proc_info.name}' (PID: {pid}) owned by '{proc_info.user}', "
                    f"administrative privileges are required.\n\n"
                    f"You will be prompted for authentication. Do you want to continue?"
                )
            )
            
            def on_dialog_response(dialog, response):
                if response == Gtk.ResponseType.YES:
                    dialog.destroy()
                    self._execute_pkexec_kill(pid, sig, proc_info)
                else:
                    dialog.destroy()
            
            dialog.connect("response", on_dialog_response)
            dialog.present()
            
        except Exception as e:
            self.logger.error(f"Error showing pkexec confirmation dialog: {e}")
    
    def _execute_pkexec_kill(self, pid, sig, proc_info):
        """Execute pkexec kill command using existing PrivilegedActions"""
        try:
            signal_num = int(sig)
            
            # Build the kill command
            cmd = f"kill -{signal_num} {pid}"
            
            self.logger.info(f"Executing pkexec command: {cmd}")
            
            # Define success and failure callbacks
            def on_success():
                self.logger.info(f"pkexec SUCCESS: terminated process {pid}")
                action_name = {
                    signal.SIGTERM: "terminated",
                    signal.SIGKILL: "killed", 
                    signal.SIGSTOP: "stopped",
                    signal.SIGCONT: "continued"
                }.get(sig, f"sent signal {sig} to")
                self._show_success_notification(f"Process '{proc_info.name}' successfully {action_name} (required admin privileges)")
                # Refresh process list immediately after a brief delay to allow the process to terminate
                def refresh_callback():
                    try:
                        self.logger.info("Executing scheduled process refresh after pkexec kill")
                        self.update_processes()
                        self.logger.info("Process refresh completed successfully")
                    except Exception as e:
                        self.logger.error(f"Error during scheduled process refresh: {e}", exc_info=True)
                    return False  # Don't repeat
                GLib.timeout_add(500, refresh_callback)  # 500ms delay for process to fully terminate
            
            def on_failure(reason):
                self.logger.info(f"pkexec FAILED: reason={reason}")
                if reason == 'canceled':
                    self.logger.info("pkexec operation cancelled by user")
                else:
                    self._show_error_dialog("Operation Failed", 
                                           f"Failed to terminate process: {reason}")
            
            # Use the existing PrivilegedActions class
            self.privileged_actions.run_pkexec_command(
                cmd, 
                success_callback=on_success,
                failure_callback=on_failure
            )
            
        except Exception as e:
            self.logger.error(f"Error executing pkexec kill: {e}")
            self._show_error_dialog("Error", f"Failed to execute command: {str(e)}")
    
    def _show_success_notification(self, message):
        """Show success notification using multiple fallback methods"""
        try:
            self.logger.info(f"SUCCESS NOTIFICATION: {message}")
            
            # Method 1: Try creating a simple dialog with better GTK4 compatibility
            try:
                # Get main window reference for proper dialog parenting
                main_window = None
                if hasattr(self.widget_factory, 'main_window'):
                    main_window = self.widget_factory.main_window
                
                dialog = self.widget_factory.create_message_dialog(
                    transient_for=main_window,
                    message_type=Gtk.MessageType.INFO,
                    buttons=Gtk.ButtonsType.OK,
                    text="Process Action Completed",
                    secondary_text=message
                )
                
                if dialog:
                    # Make dialog more visible
                    dialog.set_modal(True)
                    if main_window:
                        dialog.set_transient_for(main_window)
                    
                    def on_dialog_response(dialog, response):
                        self.logger.info(f"Success dialog closed with response: {response}")
                        dialog.destroy()
                    
                    dialog.connect("response", on_dialog_response)
                    dialog.present()
                    self.logger.info("Success dialog presented")
                    return
                    
            except Exception as e:
                self.logger.error(f"Failed to show success dialog: {e}")
            
            # Method 2: Fallback to console notification
            print(f"\n=== LinuxVitals Notification ===")
            print(f"✓ {message}")
            print(f"================================\n")
            
        except Exception as e:
            self.logger.error(f"Error showing success notification: {e}")
    
    def _show_success_dialog(self, message):
        """Legacy method - redirects to new notification system"""
        self._show_success_notification(message)
    
    def _show_error_dialog(self, title, message):
        """Show error dialog"""
        try:
            dialog = self.widget_factory.create_message_dialog(
                transient_for=self.widget_factory.main_window,
                flags=0,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text=title,
                secondary_text=message
            )
            
            def on_dialog_response(dialog, response):
                dialog.destroy()
            
            dialog.connect("response", on_dialog_response)
            dialog.present()
            
        except Exception as e:
            self.logger.error(f"Error showing error dialog: {e}")

    def show_process_properties(self, pid):
        """Show detailed properties of a process"""
        try:
            self.logger.info(f"show_process_properties called for PID {pid}")
            if pid not in self.processes:
                self.logger.error(f"Process {pid} not found for properties")
                return
            
            proc_info = self.processes[pid]
            
            # Create properties dialog
            self.logger.info(f"Creating properties dialog for {proc_info.name}")
            dialog = self.widget_factory.create_dialog(title=f"Process Properties - {proc_info.name}")
            if not dialog:
                self.logger.error("Failed to create properties dialog")
                return
            dialog.set_default_size(700, 600)
            
            content_area = dialog.get_content_area()
            
            # Create scrolled window for process details
            scrolled = Gtk.ScrolledWindow()
            scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            scrolled.set_vexpand(True)
            scrolled.set_hexpand(True)
            scrolled.set_margin_top(10)
            scrolled.set_margin_bottom(10)
            scrolled.set_margin_start(10)
            scrolled.set_margin_end(10)
            
            text_view = Gtk.TextView()
            text_view.set_editable(False)
            text_view.set_wrap_mode(Gtk.WrapMode.WORD)
            text_view.set_margin_top(10)
            text_view.set_margin_bottom(10)
            text_view.set_margin_start(10)
            text_view.set_margin_end(10)
            
            # Get detailed process information
            try:
                details = self._get_detailed_process_info(pid, proc_info)
            except Exception as e:
                details = f"Error getting detailed process information: {e}"
            
            text_buffer = text_view.get_buffer()
            text_buffer.set_text(details)
            
            scrolled.set_child(text_view)
            content_area.append(scrolled)
            
            # Add close button
            dialog.add_button("Close", Gtk.ResponseType.CLOSE)
            dialog.connect("response", lambda d, r: d.destroy())
            
            dialog.present()
            
        except Exception as e:
            self.logger.error(f"Error showing process properties: {e}")

    def _get_detailed_process_info(self, pid, proc_info):
        """Get comprehensive process information from /proc filesystem"""
        try:
            # Start with basic information
            details = """Process Information
==================================================

Basic Details:
  PID: {}
  Name: {}
  Status: {}
  User: {}
  Parent PID: {}

Performance:
  CPU Usage: {:.2f}% (of all CPU threads)
  Memory Usage: {:.1f} MB
  Command Line: {}

""".format(
                proc_info.pid,
                proc_info.name,
                proc_info.status,
                proc_info.user,
                proc_info.ppid or 'None',
                proc_info.cpu_percent,
                proc_info.memory_mb,
                proc_info.cmdline
            )

            # Read additional information from /proc filesystem
            proc_dir = '/proc/{}'.format(pid)
            
            # Get status information
            try:
                with open('{}/status'.format(proc_dir), 'r') as f:
                    status_info = {}
                    for line in f:
                        if ':' in line:
                            key, value = line.strip().split(':', 1)
                            status_info[key.strip()] = value.strip()
                
                details += "Process Status Details:\n"
                
                # Priority and scheduling
                if 'State' in status_info:
                    details += "  State: {}\n".format(status_info['State'])
                if 'Tgid' in status_info:
                    details += "  Thread Group ID: {}\n".format(status_info['Tgid'])
                if 'Ngid' in status_info:
                    details += "  NUMA Group ID: {}\n".format(status_info['Ngid'])
                
                # Memory details
                details += "\nMemory Information:\n"
                if 'VmPeak' in status_info:
                    details += "  Virtual Memory Peak: {}\n".format(status_info['VmPeak'])
                if 'VmSize' in status_info:
                    details += "  Virtual Memory Size: {}\n".format(status_info['VmSize'])
                if 'VmRSS' in status_info:
                    details += "  Physical Memory (RSS): {}\n".format(status_info['VmRSS'])
                if 'VmSwap' in status_info:
                    details += "  Swap Usage: {}\n".format(status_info['VmSwap'])
                
                # Thread information
                if 'Threads' in status_info:
                    details += "\nThread Count: {}\n".format(status_info['Threads'])
                
                # User/Group IDs
                details += "\nProcess Ownership:\n"
                if 'Uid' in status_info:
                    uids = status_info['Uid'].split()
                    details += "  Real UID: {} | Effective UID: {}\n".format(uids[0], uids[1])
                if 'Gid' in status_info:
                    gids = status_info['Gid'].split()
                    details += "  Real GID: {} | Effective GID: {}\n".format(gids[0], gids[1])
                
            except Exception as e:
                details += "  Status info unavailable: {}\n".format(e)
            
            # Get command line arguments
            try:
                with open('{}/cmdline'.format(proc_dir), 'r') as f:
                    cmdline_raw = f.read()
                    if cmdline_raw:
                        # Split on null bytes and filter empty strings
                        args = [arg for arg in cmdline_raw.split('\0') if arg]
                        details += "\nCommand Line Arguments:\n"
                        for i, arg in enumerate(args):
                            details += "  [{}]: {}\n".format(i, arg)
                    else:
                        details += "\nCommand Line: [kernel thread]\n"
            except Exception as e:
                details += "\nCommand line unavailable: {}\n".format(e)
            
            # Get environment variables (limited for security)
            try:
                with open('{}/environ'.format(proc_dir), 'r') as f:
                    environ_raw = f.read()
                    if environ_raw:
                        env_vars = [env for env in environ_raw.split('\0') if env and not any(secret in env.upper() for secret in ['PASSWORD', 'TOKEN', 'KEY', 'SECRET'])]
                        details += "\nEnvironment Variables (filtered):\n"
                        for env in env_vars[:10]:  # Limit to first 10 to avoid clutter
                            if '=' in env:
                                key, value = env.split('=', 1)
                                # Truncate very long values
                                if len(value) > 100:
                                    value = value[:97] + "..."
                                details += "  {}={}\n".format(key, value)
                        if len(env_vars) > 10:
                            details += "  ... and {} more variables\n".format(len(env_vars) - 10)
            except Exception as e:
                details += "\nEnvironment variables unavailable: {}\n".format(e)
            
            # Get file descriptor information
            try:
                fd_dir = '{}/fd'.format(proc_dir)
                if os.path.exists(fd_dir):
                    fds = os.listdir(fd_dir)
                    details += "\nFile Descriptors: {} open\n".format(len(fds))
                    
                    # Show first few file descriptors
                    for fd in sorted(fds, key=int)[:5]:
                        try:
                            target = os.readlink('{}/{}'.format(fd_dir, fd))
                            details += "  {}: {}\n".format(fd, target)
                        except:
                            details += "  {}: [access denied]\n".format(fd)
                    if len(fds) > 5:
                        details += "  ... and {} more file descriptors\n".format(len(fds) - 5)
            except Exception as e:
                details += "\nFile descriptor info unavailable: {}\n".format(e)
            
            # Get working directory
            try:
                cwd = os.readlink('{}/cwd'.format(proc_dir))
                details += "\nWorking Directory: {}\n".format(cwd)
            except Exception as e:
                details += "\nWorking directory unavailable: {}\n".format(e)
            
            # Get executable path
            try:
                exe = os.readlink('{}/exe'.format(proc_dir))
                details += "Executable: {}\n".format(exe)
            except Exception as e:
                details += "Executable path unavailable: {}\n".format(e)
            
            # Get process timing information
            try:
                with open('{}/stat'.format(proc_dir), 'r') as f:
                    stat_line = f.read().strip()
                    fields = stat_line.split()
                    if len(fields) >= 22:
                        # Calculate process start time
                        starttime_ticks = int(fields[21])
                        boot_time = self._get_boot_time()
                        if boot_time:
                            clock_ticks = os.sysconf(os.sysconf_names.get('SC_CLK_TCK', 100))
                            start_time = boot_time + (starttime_ticks / clock_ticks)
                            import datetime
                            start_dt = datetime.datetime.fromtimestamp(start_time)
                            details += "Start Time: {}\n".format(start_dt.strftime('%Y-%m-%d %H:%M:%S'))
                        
                        # Priority and nice values
                        priority = int(fields[17])
                        nice = int(fields[18])
                        details += "Priority: {} | Nice: {}\n".format(priority, nice)
                        
            except Exception as e:
                details += "Timing information unavailable: {}\n".format(e)
            
            return details
            
        except Exception as e:
            return "Error gathering process details: {}".format(e)
    
    def _get_boot_time(self):
        """Get system boot time from /proc/stat"""
        try:
            with open('/proc/stat', 'r') as f:
                for line in f:
                    if line.startswith('btime '):
                        return float(line.split()[1])
        except:
            pass
        return None

    def set_update_interval(self, interval: float) -> None:
        """Set the update interval for process monitoring"""
        self.update_interval = max(ProcessManagerConfig.MIN_UPDATE_INTERVAL, 
                                 min(ProcessManagerConfig.MAX_UPDATE_INTERVAL, interval))
        self.logger.info(f"Process update interval set to {self.update_interval} seconds")
        if self.config_manager:
            self.config_manager.set_setting("Settings", "update_interval", f"{self.update_interval:.1f}")
    
    def get_update_interval_ms(self) -> int:
        """Get the update interval in milliseconds for GLib.timeout_add"""
        return int(self.update_interval * 1000)
    
    def execute_process_action(self, action_type: str, selected_pid: int = None):
        """Execute process actions for selected process"""
        try:
            self.logger.info(f"execute_process_action called: action={action_type}, pid={selected_pid}")
            
            if not selected_pid or selected_pid <= 0:
                self.logger.warning("No process selected for action")
                return
            
            # Check if process exists
            if selected_pid not in self.processes:
                self.logger.error(f"Process {selected_pid} not found in process list")
                return
            
            proc_info = self.processes[selected_pid]
            self.logger.info(f"Process info: name={proc_info.name}, user={proc_info.user}")
            
            signal_map = {
                'end': signal.SIGTERM,
                'kill': signal.SIGKILL,
                'stop': signal.SIGSTOP,
                'continue': signal.SIGCONT
            }
            
            if action_type in signal_map:
                self.logger.info(f"Calling end_process for {selected_pid} with signal {signal_map[action_type]}")
                self.end_process(selected_pid, signal_map[action_type])
            elif action_type == 'restart':
                self._restart_process(selected_pid)
            elif action_type == 'properties':
                self.show_process_properties(selected_pid)
            else:
                self.logger.error(f"Unknown process action: {action_type}")
                
        except Exception as e:
            self.logger.error(f"Error executing process action {action_type}: {e}")
    
    def _restart_process(self, pid: int):
        """Restart a process (terminate and let system restart it)"""
        try:
            if pid not in self.processes:
                self.logger.error(f"Process {pid} not found")
                return
            
            proc_info = self.processes[pid]
            self.logger.info(f"Restarting process {proc_info.name} (PID: {pid}) - sending SIGTERM")
            
            # Just terminate the process - if it's a service, the system will restart it
            self.kill_process_confirmed(pid, signal.SIGTERM)
            
            return  # Skip the old dialog code
            
            # Show confirmation dialog first
            dialog = self.widget_factory.create_message_dialog(
                transient_for=self.widget_factory.main_window,
                flags=0,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.YES_NO,
                text="Restart Process?",
                secondary_text=(
                    f"Are you sure you want to restart process '{proc_info.name}' (PID: {pid})?\n\n"
                    f"This will terminate the process and rely on the system to restart it. "
                    f"Note that not all processes will automatically restart."
                )
            )
            
            def on_dialog_response(dialog, response):
                if response == Gtk.ResponseType.YES:
                    dialog.destroy()
                    self.logger.info(f"Attempting to restart process {proc_info.name} (PID: {pid})")
                    # Use SIGTERM to gracefully terminate the process
                    self.end_process(pid, signal.SIGTERM)
                else:
                    dialog.destroy()
            
            dialog.connect("response", on_dialog_response)
            dialog.present()
            
        except Exception as e:
            self.logger.error(f"Error restarting process {pid}: {e}")
    
    def update_selected_process(self):
        """Update the currently selected process PID"""
        try:
            if not self.process_selection:
                self.selected_process_pid = None
                return
            
            model, tree_iter = self.process_selection.get_selected()
            pid = model.get_value(tree_iter, 0) if tree_iter else None
            if pid and pid > 0:
                self.selected_process_pid = pid
            else:   # nothing selected, or a row that isn't a process (zram)
                self.selected_process_pid = None
                
        except Exception as e:
            self.logger.error(f"Error updating selected process: {e}")
            self.selected_process_pid = None
    
    def get_selected_process_pid(self) -> Optional[int]:
        """Get the currently selected process PID"""
        self.update_selected_process()
        return self.selected_process_pid

    def get_process_summary(self) -> str:
        """Get a summary of running processes"""
        try:
            total_processes = len(self.processes)
            return f"Processes: {total_processes}"
        except:
            return "Processes: N/A"