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

import copy
import json
import os
import atexit
import shlex
import shutil
import subprocess
import sys
import tempfile
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib
from utils import system_fingerprint

class SettingsApplier:
    APPLY_SCRIPT_PATH = "/usr/local/bin/apply_linuxvitals_settings.sh"
    AMD_POWER_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    'utils', 'amd_power_limits.py')
    CURVE_OPTIMIZER_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                          'utils', 'amd_curve_optimizer.py')
    SERVICE_PATH = "/etc/systemd/system/linuxvitals.service"

    def __init__(self, logger, global_state, gui_components, widget_factory, cpu_file_search, privileged_actions, config_manager):
        # References to instances
        self.logger = logger
        self.global_state = global_state
        self.gui_components = gui_components
        self.widget_factory = widget_factory
        self.cpu_file_search = cpu_file_search
        self.privileged_actions = privileged_actions
        self.config_manager = config_manager

        self.applied_settings = {}
        self.settings_applied = False  # Track if any settings have been applied
        self.settings_applied_on_boot = False  # Track if any settings have been applied across startups
        self.systemd_compatible = False  # Track systemd compatibility

    def is_systemd_available(self):
        """Check if systemd is available and active as the init system"""
        try:
            # Check if running in WSL (Windows Subsystem for Linux)
            if self.is_wsl_environment():
                self.logger.info("WSL environment detected - Apply On Boot not supported")
                return False
            
            # Check if systemd is installed
            if shutil.which('systemctl') is None:
                self.logger.info("systemctl command not found - systemd not installed")
                return False

            # Check if systemd is running as PID 1 (the init system)
            try:
                with open('/proc/1/comm', 'r') as f:
                    init_name = f.read().strip()
                if init_name != 'systemd':
                    self.logger.info(f"System is using {init_name} as init, not systemd")
                    return False
            except (OSError, IOError) as e:
                self.logger.warning(f"Could not determine init system: {e}")
                # Continue with other checks

            # Check if systemd is actually functional
            result = subprocess.run(['systemctl', 'is-system-running'], 
                                    stdout=subprocess.PIPE, 
                                    stderr=subprocess.PIPE, 
                                    text=True, 
                                    timeout=5)
            # systemctl is-system-running returns various states, but if it runs without error,
            # systemd is functional (even if the state is "degraded" or "maintenance")
            if result.returncode in [0, 1]:  # 0 = running, 1 = degraded (still functional)
                self.logger.info("Systemd is available and functional")
                return True
            else:
                self.logger.info(f"Systemd not functional: {result.stdout.strip()}")
                return False

        except subprocess.TimeoutExpired:
            self.logger.warning("Timeout while checking systemd status")
            return False
        except Exception as e:
            self.logger.error(f"Error checking systemd availability: {e}")
            return False

    def is_wsl_environment(self):
        """Check if running in Windows Subsystem for Linux (WSL)"""
        try:
            # Check for WSL version file
            if os.path.exists('/proc/version'):
                with open('/proc/version', 'r') as f:
                    version_info = f.read().lower()
                    if 'microsoft' in version_info or 'wsl' in version_info:
                        return True
            
            # Check for WSL environment variable
            if os.environ.get('WSL_DISTRO_NAME') or os.environ.get('WSLENV'):
                return True
                
            # Check for Windows filesystem mounted at /mnt/c
            if os.path.exists('/mnt/c/Windows'):
                return True
                
            return False
            
        except Exception as e:
            self.logger.warning(f"Error checking WSL environment: {e}")
            return False

    def initialize_settings_file(self):
        try:
            # Check systemd compatibility first
            self.systemd_compatible = self.is_systemd_available()
            
            if self.systemd_compatible:
                # Check if the apply script or systemd service exists
                if os.path.exists(self.APPLY_SCRIPT_PATH) or os.path.exists(self.SERVICE_PATH):
                    self.logger.info("Apply script or systemd service found, enabling Apply On Boot checkbutton.")
                    self.settings_applied_on_boot = True
                    self.global_state.previous_boot_checkbutton_state = True
                    # Only set active if we have a valid checkbutton
                    if hasattr(self, 'apply_on_boot_checkbutton') and self.apply_on_boot_checkbutton is not None:
                        self.global_state.ignore_boot_checkbutton_toggle = True
                        self.apply_on_boot_checkbutton.set_active(True)
                        self.global_state.ignore_boot_checkbutton_toggle = False
                else:
                    self.logger.info("No apply script or systemd service found.")
            else:
                self.logger.info("Systemd not compatible - Apply On Boot will be disabled")

            # Always call update_checkbutton_sensitivity after checking compatibility
            self.update_checkbutton_sensitivity()

            self.logger.info("Settings applier initialized.")
        except Exception as e:
            self.logger.error(f"Failed to initialize settings applier: {e}")

    def setup_gui_components(self):
        try:
            self.checked_threads = self.gui_components['cpu_max_min_checkbuttons']
            self.min_scales = self.gui_components['cpu_min_scales']
            self.max_scales = self.gui_components['cpu_max_scales']
            self.governor_combobox = self.gui_components['governor_dropdown']
            self.boost_checkbutton = self.gui_components['boost_checkbutton']
            self.tdp_scale = self.gui_components['tdp_scale']
            self.pbo_curve_scale = self.gui_components['pbo_curve_scale']
            self.epb_combobox = self.gui_components['epb_dropdown']
            self.settings_window = self.gui_components['settings_window']
            self.apply_on_boot_checkbutton = self.gui_components['apply_on_boot_checkbutton']
        except KeyError as e:
            self.logger.error(f"Error setting up apply_settings gui_components: Component {e} not found")

    def load_applied_settings(self):
        """Load applied settings from the existing config file"""
        try:
            # Load each setting type from the config file
            self.applied_settings = {}
            
            # Load min speeds
            min_speeds = {}
            for i in range(self.cpu_file_search.thread_count):
                setting_key = f"min_speed_thread_{i}"
                value = self.config_manager.get_setting('AppliedSettings', setting_key)
                if value:
                    min_speeds[str(i)] = float(value)
            if min_speeds:
                self.applied_settings["min_speeds"] = min_speeds
            
            # Load max speeds
            max_speeds = {}
            for i in range(self.cpu_file_search.thread_count):
                setting_key = f"max_speed_thread_{i}"
                value = self.config_manager.get_setting('AppliedSettings', setting_key)
                if value:
                    max_speeds[str(i)] = float(value)
            if max_speeds:
                self.applied_settings["max_speeds"] = max_speeds
            
            # Load other settings
            governor = self.config_manager.get_setting('AppliedSettings', 'governor')
            if governor:
                self.applied_settings["governor"] = governor
            
            boost = self.config_manager.get_setting('AppliedSettings', 'boost')
            if boost:
                self.applied_settings["boost"] = boost.lower() == 'true'
            
            tdp = self.config_manager.get_setting('AppliedSettings', 'tdp')
            if tdp:
                self.applied_settings["tdp"] = int(tdp)
            
            # AMD power limits: amd_power_<ppt|stapm|fast|slow> = mW
            amd_power = {}
            for option in self.config_manager.get_options('AppliedSettings'):
                if option.startswith('amd_power_'):
                    value = self.config_manager.get_setting('AppliedSettings', option)
                    key = option[len('amd_power_'):]
                    if value:
                        amd_power[key] = value if key == 'mode' else int(value)
            if amd_power:
                self.applied_settings["amd_power"] = amd_power

            # "tdp" on AMD was sent with RSMU 0x53: that is the PPT limit on
            # Ryzen 3000/5000 desktop (kept, as the PPT setting), but a
            # different command on other AMD CPUs (dropped)
            if "tdp" in self.applied_settings and self.cpu_file_search.cpu_type != "Intel":
                from utils import amd_power_limits, amd_smu
                old = self.applied_settings.pop("tdp")
                self.config_manager.remove_setting('AppliedSettings', 'tdp')
                if amd_smu.codename() in (amd_smu.MATISSE, amd_smu.VERMEER):
                    self.applied_settings.setdefault("amd_power", {})["ppt"] = old
                    self.config_manager.set_setting('AppliedSettings', 'amd_power_ppt', str(old))
                    self.logger.info(f"Moved the old AMD tdp setting ({old} mW) to amd_power_ppt")
                else:
                    self.logger.info("Removed the old AMD tdp setting (not a PPT command on this CPU)")

            # "pbo_offset" was saved by the earlier PBO code, which never
            # worked (it wrote text where ryzen_smu expects binary values)
            if self.config_manager.get_setting('AppliedSettings', 'pbo_offset') is not None:
                self.config_manager.remove_setting('AppliedSettings', 'pbo_offset')
                self.logger.info("Removed the old pbo_offset setting (replaced by curve_optimizer)")

            curve_optimizer = self.config_manager.get_setting('AppliedSettings', 'curve_optimizer')
            if curve_optimizer:
                self.applied_settings["curve_optimizer"] = int(curve_optimizer)
            igpu_offset = self.config_manager.get_setting('AppliedSettings', 'igpu_curve_optimizer')
            if igpu_offset:
                self.applied_settings["igpu_curve_optimizer"] = int(igpu_offset)
            
            epb = self.config_manager.get_setting('AppliedSettings', 'epb')
            if epb:
                self.applied_settings["epb"] = epb

            # GPU clocks: gpu_clock_<gpu key> = MHz ("gpu_clock" alone is the
            # Sky1 setting of earlier versions)
            gpu_clocks = {}
            for option in self.config_manager.get_options('AppliedSettings'):
                if option == 'gpu_clock' or option.startswith('gpu_clock_'):
                    value = self.config_manager.get_setting('AppliedSettings', option)
                    if value:
                        gpu_clocks[option[10:] or 'legacy'] = int(value)
            if gpu_clocks:
                self.applied_settings["gpu_clocks"] = gpu_clocks

            # GPU clock offsets: gpu_offset_<core|memory>_<gpu key> = MHz
            gpu_offsets = {}
            for option in self.config_manager.get_options('AppliedSettings'):
                for clock in ('core', 'memory'):
                    prefix = f'gpu_offset_{clock}_'
                    if option.startswith(prefix):
                        value = self.config_manager.get_setting('AppliedSettings', option)
                        if value:
                            gpu_offsets.setdefault(option[len(prefix):], {})[clock] = int(value)
            if gpu_offsets:
                self.applied_settings["gpu_offsets"] = gpu_offsets

            # The CPU the settings were saved on (TDP and PBO values are CPU specific)
            cpu_model = self.config_manager.get_setting('AppliedSettings', 'cpu_model')
            if cpu_model:
                self.applied_settings["cpu_model"] = cpu_model

            # Settings saved in an earlier session count as applied
            if any(k != "cpu_model" for k in self.applied_settings):
                self.settings_applied = True
            
            self.logger.info("Applied settings loaded from config.")
        except Exception as e:
            self.logger.error(f"Failed to load applied settings: {e}")
            self.applied_settings = {}

    def save_settings(self):
        """Save applied settings to the existing config file"""
        try:
            # Save min speeds
            min_speeds = self.applied_settings.get("min_speeds", {})
            for thread_id, speed in min_speeds.items():
                setting_key = f"min_speed_thread_{thread_id}"
                self.config_manager.set_setting('AppliedSettings', setting_key, str(speed))
            
            # Save max speeds
            max_speeds = self.applied_settings.get("max_speeds", {})
            for thread_id, speed in max_speeds.items():
                setting_key = f"max_speed_thread_{thread_id}"
                self.config_manager.set_setting('AppliedSettings', setting_key, str(speed))
            
            # Save other settings
            if "governor" in self.applied_settings:
                self.config_manager.set_setting('AppliedSettings', 'governor', self.applied_settings["governor"])
            
            if "boost" in self.applied_settings:
                self.config_manager.set_setting('AppliedSettings', 'boost', str(self.applied_settings["boost"]))
            
            if "tdp" in self.applied_settings:
                self.config_manager.set_setting('AppliedSettings', 'tdp', str(self.applied_settings["tdp"]))
            
            if "curve_optimizer" in self.applied_settings:
                self.config_manager.set_setting('AppliedSettings', 'curve_optimizer',
                                                str(self.applied_settings["curve_optimizer"]))

            for key, mw in self.applied_settings.get("amd_power", {}).items():
                self.config_manager.set_setting('AppliedSettings', f'amd_power_{key}', str(mw))

            if "igpu_curve_optimizer" in self.applied_settings:
                self.config_manager.set_setting('AppliedSettings', 'igpu_curve_optimizer',
                                                str(self.applied_settings["igpu_curve_optimizer"]))
            
            if "epb" in self.applied_settings:
                self.config_manager.set_setting('AppliedSettings', 'epb', self.applied_settings["epb"])

            for key, mhz in self.applied_settings.get("gpu_clocks", {}).items():
                option = 'gpu_clock' if key == 'legacy' else f'gpu_clock_{key}'
                self.config_manager.set_setting('AppliedSettings', option, str(mhz))

            for key, values in self.applied_settings.get("gpu_offsets", {}).items():
                for clock, mhz in values.items():
                    self.config_manager.set_setting('AppliedSettings', f'gpu_offset_{clock}_{key}', str(mhz))

            # Remember the CPU, to tell later whether TDP / PBO still apply
            self.applied_settings["cpu_model"] = system_fingerprint.cpu_identity()
            self.config_manager.set_setting('AppliedSettings', 'cpu_model', self.applied_settings["cpu_model"])
            
            self.settings_applied = True
            self.update_checkbutton_sensitivity()
            self.logger.info("Applied settings saved to config successfully.")
        except Exception as e:
            self.logger.error(f"Failed to save applied settings: {e}")

    def set_gpu_clock_setting(self, gpu_key, mhz):
        """Remember a GPU's clock for Apply on Boot; None means default (forget it)."""
        gpu_clocks = self.applied_settings.setdefault("gpu_clocks", {})
        # A clock set now replaces the single Sky1 setting of earlier versions
        if gpu_clocks.pop('legacy', None) is not None:
            self.config_manager.remove_setting('AppliedSettings', 'gpu_clock')
        if mhz is None:
            gpu_clocks.pop(gpu_key, None)
            self.config_manager.remove_setting('AppliedSettings', f'gpu_clock_{gpu_key}')
        else:
            gpu_clocks[gpu_key] = mhz
        self.save_settings()

    def set_gpu_offset_setting(self, gpu_key, values):
        """Remember a GPU's clock offsets for Apply on Boot; all 0 forgets them."""
        gpu_offsets = self.applied_settings.setdefault("gpu_offsets", {})
        if not any(values.values()):
            gpu_offsets.pop(gpu_key, None)
            for clock in ('core', 'memory'):
                self.config_manager.remove_setting('AppliedSettings', f'gpu_offset_{clock}_{gpu_key}')
        else:
            gpu_offsets[gpu_key] = dict(values)
        self.save_settings()

    def set_amd_power_setting(self, values):
        """Remember AMD power limits ({key: mW}) for Apply on Boot"""
        for key in self.applied_settings.get("amd_power", {}):
            if key not in values:
                self.config_manager.remove_setting('AppliedSettings', f'amd_power_{key}')
        self.applied_settings["amd_power"] = dict(values)
        self.save_settings()

    def set_igpu_curve_optimizer_setting(self, offset):
        """Remember the iGPU curve offset for Apply on Boot; 0 forgets it"""
        if offset:
            self.applied_settings["igpu_curve_optimizer"] = int(offset)
        else:
            self.applied_settings.pop("igpu_curve_optimizer", None)
            self.config_manager.remove_setting('AppliedSettings', 'igpu_curve_optimizer')
        self.save_settings()

    def set_curve_optimizer_setting(self, offset):
        """Remember the Curve Optimizer offset for Apply on Boot; 0 forgets it"""
        if offset:
            self.applied_settings["curve_optimizer"] = int(offset)
        else:
            self.applied_settings.pop("curve_optimizer", None)
            self.config_manager.remove_setting('AppliedSettings', 'curve_optimizer')
        self.save_settings()

    def update_checkbutton_sensitivity(self):
        try:
            # Only enable if systemd is compatible AND settings have been applied
            if self.apply_on_boot_checkbutton is not None:
                # If systemd is not compatible, permanently disable the checkbutton
                if not self.systemd_compatible:
                    self.apply_on_boot_checkbutton.set_sensitive(False)
                    self.global_state.ignore_boot_checkbutton_toggle = True
                    self.apply_on_boot_checkbutton.set_active(False)
                    self.global_state.ignore_boot_checkbutton_toggle = False
                    self.logger.info("Apply On Boot checkbutton disabled due to systemd incompatibility")
                elif self.settings_applied or self.settings_applied_on_boot:
                    # Only enable if systemd is compatible and settings have been applied
                    self.apply_on_boot_checkbutton.set_sensitive(True)
                else:
                    # Systemd compatible but no settings applied yet
                    self.apply_on_boot_checkbutton.set_sensitive(False)
        except Exception as e:
            self.logger.error(f"Failed to update the Apply On Boot checkbutton sensitivity: {e}")

    def revert_checkbutton_state(self):
        # Only revert if the checkbutton exists
        if self.apply_on_boot_checkbutton is not None:
            self.global_state.ignore_boot_checkbutton_toggle = True
            self.apply_on_boot_checkbutton.set_active(self.global_state.previous_boot_checkbutton_state)
            self.global_state.ignore_boot_checkbutton_toggle = False

    def generate_boot_script(self, settings, allow_empty=False):
        """Content of the Apply on Boot script for settings (a dict like
        applied_settings), or None if there is nothing to apply."""
        try:
            commands = []

            min_speeds = settings.get("min_speeds", {})
            max_speeds = settings.get("max_speeds", {})

            for i in range(self.cpu_file_search.thread_count):
                min_speed = min_speeds.get(str(i))
                max_speed = max_speeds.get(str(i))
                self.logger.info(f"Thread {i}: min_speed={min_speed}, max_speed={max_speed}")

                if min_speed is not None and max_speed is not None:
                    max_file = self.cpu_file_search.cpu_files['scaling_max_files'].get(i)
                    min_file = self.cpu_file_search.cpu_files['scaling_min_files'].get(i)
                    if max_file and min_file:
                        commands.append(f'echo {int(max_speed * 1000)} | tee {max_file} > /dev/null')
                        commands.append(f'echo {int(min_speed * 1000)} | tee {min_file} > /dev/null')
                    else:
                        self.logger.error(f"Scaling min or max file not found for thread {i}")

            governor = settings.get("governor")
            if governor and governor != "Select Governor":
                for i in range(self.cpu_file_search.thread_count):
                    governor_file = self.cpu_file_search.cpu_files["governor_files"].get(i)
                    if governor_file:
                        commands.append(f'echo {governor} | tee {governor_file} > /dev/null')
                    else:
                        self.logger.error(f"Governor file not found for thread {i}")

            boost = settings.get("boost")
            if boost is not None:
                if self.cpu_file_search.cpu_type == "Other":
                    boost_value = '1' if boost else '0'
                    for i in range(self.cpu_file_search.thread_count):
                        boost_file = self.cpu_file_search.cpu_files["boost_files"].get(i)
                        if boost_file:
                            commands.append(f'echo {boost_value} | tee {boost_file} > /dev/null')
                        else:
                            self.logger.error(f"Boost file not found for thread {i}")
                else:
                    boost_value = '0' if boost else '1'
                    boost_file = self.cpu_file_search.intel_boost_path
                    if boost_file:
                        commands.append(f'echo {boost_value} | tee {boost_file} > /dev/null')
                    else:
                        self.logger.error(f"Intel boost file not found")

            tdp = settings.get("tdp")
            if tdp is not None:
                tdp_file = self.cpu_file_search.intel_tdp_files.get("tdp")
                if tdp_file:
                    commands.append(f'echo {int(tdp)} | tee {tdp_file} > /dev/null')
                else:
                    self.logger.error("TDP file not found")

            amd_power = settings.get("amd_power")
            if amd_power:
                commands.append(" ".join(shlex.quote(a) for a in (
                    os.path.realpath(sys.executable), '-I', self.AMD_POWER_SCRIPT,
                    *[a for k, v in sorted(amd_power.items()) for a in (f'--{k}', str(v))])))

            offsets = [a for key, option in (("curve_optimizer", '--offset'),
                                             ("igpu_curve_optimizer", '--igpu-offset'))
                       if settings.get(key) for a in (option, str(int(settings[key])))]
            if offsets:
                commands.append(" ".join(shlex.quote(a) for a in (
                    os.path.realpath(sys.executable), '-I', self.CURVE_OPTIMIZER_SCRIPT, *offsets)))

            epb = settings.get("epb")
            if epb and epb != "Select Energy Performance Bias":
                bias_value = int(epb.split()[0])
                for i in range(self.cpu_file_search.thread_count):
                    bias_file = self.cpu_file_search.cpu_files["epb_files"].get(i)
                    if bias_file:
                        commands.append(f'echo {bias_value} | tee {bias_file} > /dev/null')
                    else:
                        self.logger.error(f"Intel energy_perf_bias files not found for thread {i}")

            gpu_clocks = settings.get("gpu_clocks")
            gpu_manager = getattr(self, 'gpu_manager', None)
            if gpu_clocks and gpu_manager:
                commands.extend(gpu_manager.boot_commands(gpu_clocks))

            gpu_offsets = settings.get("gpu_offsets")
            if gpu_offsets and gpu_manager:
                commands.extend(gpu_manager.boot_offset_commands(gpu_offsets))

            if not commands and not allow_empty:
                return None

            # Apply only on the hardware the settings were saved for: after a
            # firmware, board, CPU or GPU change LinuxVitals checks them first
            guard = system_fingerprint.bash_guard(
                system_fingerprint.HARDWARE_ITEMS + self._gpu_identity_items(settings),
                "LinuxVitals: the hardware or firmware changed since the settings were saved; "
                "not applying them. Open LinuxVitals to check them.")
            return "\n".join(["#!/bin/bash", guard] + (commands or ["# nothing to apply"])) + "\n"
        except Exception as e:
            self.logger.error(f"Error creating the Apply on Boot script: {e}")
            return None

    def _gpu_identity_items(self, settings):
        """(path, kind) of the ids of the GPUs that settings has values for"""
        gpu_manager = getattr(self, 'gpu_manager', None)
        keys = set(settings.get("gpu_clocks", {})) | set(settings.get("gpu_offsets", {}))
        return gpu_manager.gpu_identity_items(keys) if gpu_manager and keys else []

    def generate_service(self, settings):
        # A GPU clock must be set after cix-gpu-tune.service (cix-gpu-dkms)
        # has applied its own clocks. That service runs after
        # multi-user.target, so ordering after it requires hooking into
        # graphical.target instead (multi-user.target would be a cycle).
        # After= on a unit that doesn't exist is ignored.
        if settings.get("gpu_clocks"):
            unit_order = "After=cix-gpu-tune.service\n"
            wanted_by = "graphical.target"
        else:
            unit_order = ""
            wanted_by = "multi-user.target"
        # NVIDIA clock offsets: after the driver's persistence daemon
        # (ignored if it isn't installed)
        if settings.get("gpu_offsets"):
            unit_order += "After=nvidia-persistenced.service\n"

        return f"""[Unit]
Description=Apply LinuxVitals settings
{unit_order}
[Service]
Type=oneshot
ExecStart={self.APPLY_SCRIPT_PATH}
TimeoutSec=0
RemainAfterExit=yes

[Install]
WantedBy={wanted_by}
"""

    def install_boot_files_command(self, settings, start=False, allow_empty=False):
        """Root shell command installing the boot script and service for
        settings, or None if there is nothing to apply. The files are written
        to a private temporary directory first (not a fixed /tmp path, which
        another user could create beforehand)."""
        script = self.generate_boot_script(settings, allow_empty=allow_empty)
        if script is None:
            return None
        tmp_dir = tempfile.mkdtemp(prefix='linuxvitals-boot-')
        script_path = os.path.join(tmp_dir, 'apply_linuxvitals_settings.sh')
        service_path = os.path.join(tmp_dir, 'linuxvitals.service')
        with open(script_path, 'w') as f:
            f.write(script)
        with open(service_path, 'w') as f:
            f.write(self.generate_service(settings))
        q = shlex.quote
        install = (f"install -m 0755 -o root -g root {q(script_path)} {q(self.APPLY_SCRIPT_PATH)} && "
                   f"install -m 0644 -o root -g root {q(service_path)} {q(self.SERVICE_PATH)} && "
                   "systemctl daemon-reload && systemctl reenable linuxvitals.service")
        if start:
            install += " && systemctl start linuxvitals.service"
        # Clean up the temporary files either way, keeping the exit status
        return f"( {install} ); lv_status=$?; rm -rf {q(tmp_dir)}; exit $lv_status"

    def apply_on_boot_active(self):
        return os.path.exists(self.APPLY_SCRIPT_PATH) and os.path.exists(self.SERVICE_PATH)

    @staticmethod
    def merge_settings(base, pending):
        """applied settings with pending changes applied on top: a GPU clock
        of None (default) or all-zero GPU offsets remove that GPU's entry"""
        merged = copy.deepcopy(base)
        for key, value in pending.items():
            if key in ("gpu_clocks", "gpu_offsets"):
                group = merged.setdefault(key, {})
                for gpu_key, v in value.items():
                    if v is None or (isinstance(v, dict) and not any(v.values())):
                        group.pop(gpu_key, None)
                    else:
                        group[gpu_key] = v
                if not group:
                    merged.pop(key)
            elif value is None:
                merged.pop(key, None)   # e.g. a Curve Optimizer offset reset to 0
            else:
                merged[key] = value
        return merged

    def boot_update_command(self, pending):
        """For PrivilegedActions: while Apply on Boot is on, the command that
        rewrites the boot script with pending (the setting being applied),
        so it runs in the same password prompt as the setting itself"""
        if not self.systemd_compatible or not self.apply_on_boot_active():
            return None
        merged = self.merge_settings(self.applied_settings, pending)
        return self.install_boot_files_command(merged, allow_empty=True)

    def create_apply_script(self):
        """Write the boot script for the saved settings to a temporary file"""
        self.load_applied_settings()
        script = self.generate_boot_script(self.applied_settings)
        if script is None:
            self.logger.error("No commands generated to execute.")
            return None
        tmp_dir = tempfile.mkdtemp(prefix='linuxvitals-boot-')
        path = os.path.join(tmp_dir, 'apply_linuxvitals_settings.sh')
        with open(path, 'w') as f:
            f.write(script)
        return path

    # ---- checking saved settings against the current hardware ----

    def _drop(self, dropped, description, options):
        for option in options:
            self.config_manager.remove_setting('AppliedSettings', option)
        dropped.append(description)
        self.logger.warning(f"Saved setting dropped: {description}")

    def validate_applied_settings(self):
        """Drop saved settings that don't fit the current hardware any more
        (after a kernel, firmware or hardware change). Returns a description
        of each dropped setting."""
        dropped = []
        settings = self.applied_settings
        cfs = self.cpu_file_search
        files = cfs.cpu_files
        try:
            # CPU frequency limits: inside the allowed range (or the scale
            # limits, if the user turned the range limit off)
            min_speeds, max_speeds = settings.get("min_speeds", {}), settings.get("max_speeds", {})
            if min_speeds or max_speeds:
                cpu_manager = getattr(self, 'cpu_manager', None)
                lows, highs = cpu_manager.get_allowed_cpu_frequency() if cpu_manager else ([], [])
                unlimited = self.config_manager.get_setting('Settings', 'disable_scale_limits', 'False') == 'True'
                for thread in sorted(set(min_speeds) | set(max_speeds), key=int):
                    i = int(thread)
                    lo_set, hi_set = min_speeds.get(thread), max_speeds.get(thread)
                    if unlimited:
                        lo, hi = self.global_state.SCALE_MIN, self.global_state.SCALE_MAX
                    else:
                        lo = lows[i] if i < len(lows) else None
                        hi = highs[i] if i < len(highs) else None
                    reason = None
                    if i >= cfs.thread_count or not files['scaling_max_files'].get(i) \
                            or not files['scaling_min_files'].get(i):
                        reason = "this CPU thread has no frequency control now"
                    elif lo_set is None or hi_set is None:
                        reason = "incomplete setting"
                    elif lo is None or not (lo - 1 <= lo_set <= hi_set <= hi + 1):
                        reason = f"allowed now: {lo:.0f}-{hi:.0f} MHz" if lo is not None else "no allowed range"
                    if reason:
                        self._drop(dropped, f"CPU {i} frequency limits {lo_set or 0:.0f}-{hi_set or 0:.0f} MHz ({reason})",
                                   [f"min_speed_thread_{thread}", f"max_speed_thread_{thread}"])

            governor = settings.get("governor")
            if governor:
                available = set()
                for path in files['available_governors_files'].values():
                    try:
                        with open(path) as f:
                            available.update(f.read().split())
                    except OSError:
                        pass
                if governor not in available:
                    self._drop(dropped, f"CPU governor '{governor}' (not offered now)", ['governor'])

            if "boost" in settings:
                boost_files = [cfs.intel_boost_path] + list(files['boost_files'].values())
                if not any(p and os.path.exists(p) for p in boost_files):
                    self._drop(dropped, "CPU boost (no boost control now)", ['boost'])

            if settings.get("epb") and not any(os.path.exists(p) for p in files['epb_files'].values()):
                self._drop(dropped, "Intel energy performance bias (not available now)", ['epb'])

            # TDP and PBO values can't be read back from the CPU, so they are
            # only kept for the CPU they were set on
            saved_cpu = settings.get("cpu_model")
            cpu_changed = bool(saved_cpu) and saved_cpu != system_fingerprint.cpu_identity()
            if "tdp" in settings:
                if cpu_changed:
                    self._drop(dropped, "TDP (set for a different CPU)", ['tdp'])
                elif not cfs.intel_tdp_files.get("tdp"):
                    self._drop(dropped, "TDP (no Intel TDP control now)", ['tdp'])
            if "amd_power" in settings:
                from utils import amd_power_limits
                _codename, family = amd_power_limits.detect()
                keys = {limit.key for limit in family.limits} if family else set()
                text = ", ".join(f"{k} {v}" if k == 'mode' else f"{k} {v} °C" if k == 'tctl'
                                 else f"{k} {v / 1000:g} W" for k, v in settings["amd_power"].items())
                options = [f"amd_power_{k}" for k in settings["amd_power"]]
                if cpu_changed:
                    self._drop(dropped, f"AMD power limits {text} (set for a different CPU)", options)
                elif not set(settings["amd_power"]) <= keys | {'mode'} or (
                        'mode' in settings["amd_power"] and settings["amd_power"]['mode'] not in family.modes):
                    self._drop(dropped, f"AMD power limits {text} (not supported on this CPU)", options)
            if "igpu_curve_optimizer" in settings:
                from utils import amd_curve_optimizer
                igpu = amd_curve_optimizer.detect_igpu()
                offset = settings["igpu_curve_optimizer"]
                if cpu_changed or igpu is None or not igpu.low <= offset <= igpu.high:
                    self._drop(dropped, f"iGPU curve offset {offset:+d} (not supported on this CPU)",
                               ['igpu_curve_optimizer'])
            if "curve_optimizer" in settings:
                from utils import amd_curve_optimizer
                family = amd_curve_optimizer.detect()
                offset = settings["curve_optimizer"]
                if cpu_changed:
                    self._drop(dropped, f"Curve Optimizer {offset:+d} (set for a different CPU)", ['curve_optimizer'])
                elif family is None or not family.low <= offset <= family.high:
                    self._drop(dropped, f"Curve Optimizer {offset:+d} (not supported on this CPU)", ['curve_optimizer'])

            gpu_manager = getattr(self, 'gpu_manager', None)
            if gpu_manager:
                for key, reason in gpu_manager.invalid_saved_clocks(settings.get("gpu_clocks", {})):
                    self._drop(dropped, reason, ['gpu_clock' if key == 'legacy' else f'gpu_clock_{key}'])
                for key, reason in gpu_manager.invalid_saved_offsets(settings.get("gpu_offsets", {})):
                    self._drop(dropped, reason, [f'gpu_offset_core_{key}', f'gpu_offset_memory_{key}'])
        except Exception as e:
            self.logger.error(f"Error checking saved settings: {e}")

        if dropped:
            self.load_applied_settings()
        return dropped

    def check_saved_settings(self, system_changes, parent=None):
        """At startup: drop saved settings that don't fit any more, and offer
        to update the boot script if it no longer matches the settings (the
        settings changed, or the kernel moved the files it writes to)."""
        self.load_applied_settings()
        dropped = self.validate_applied_settings()

        boot_outdated = False
        if self.systemd_compatible and self.apply_on_boot_active():
            try:
                with open(self.APPLY_SCRIPT_PATH) as f:
                    installed = f.read()
            except OSError:
                installed = None
            wanted = self.generate_boot_script(self.applied_settings, allow_empty=True)
            boot_outdated = installed is not None and wanted is not None and installed != wanted

        if system_changes:
            self.logger.info("Checked saved settings after a system change: "
                             f"{len(dropped)} dropped, boot script {'outdated' if boot_outdated else 'up to date'}")
        if dropped or boot_outdated:
            self.show_saved_settings_notice(dropped, boot_outdated, parent)

    def update_boot_files(self, done=None):
        """Rewrite the boot script and service for the saved settings"""
        command = self.install_boot_files_command(self.applied_settings, allow_empty=True)
        if not command:
            return

        def success():
            self.logger.info("Apply on Boot script updated.")
            if done:
                done(None)

        def failure(error):
            self.logger.error(f"Updating the Apply on Boot script failed: {error}")
            if done:
                done(error)

        self.privileged_actions.run_pkexec_command(command, success_callback=success, failure_callback=failure)

    def show_saved_settings_notice(self, dropped, boot_outdated, parent=None):
        try:
            window = self.widget_factory.create_window("Saved Settings Checked", parent, 450, 100)
            box = self.widget_factory.create_box(window)
            lines = []
            if dropped:
                lines.append("These saved settings no longer fit this system and were removed:\n")
                lines += [f"  \u2022 {d}" for d in dropped]
                lines.append("")
            if boot_outdated:
                lines.append("The Apply on Boot script no longer matches your saved settings or\n"
                             "this system (for example after a kernel or firmware update).\n"
                             "Until it is updated, it applies the old settings at boot.")
            label = self.widget_factory.create_label(
                box, "\n".join(lines), margin_start=10, margin_end=10, margin_top=10, margin_bottom=10)
            label.set_wrap(True)

            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            buttons.set_halign(Gtk.Align.END)
            buttons.set_margin_end(10)
            buttons.set_margin_bottom(10)
            box.append(buttons)

            if boot_outdated:
                def update(_button):
                    update_button.set_sensitive(False)
                    def done(error):
                        label.set_text("Apply on Boot script updated." if error is None
                                       else f"Updating the Apply on Boot script failed: {error}")
                    self.update_boot_files(done)
                update_button = self.widget_factory.create_button(buttons, "Update Boot Script", update)
            ok_button = self.widget_factory.create_button(buttons, "OK", lambda _b: window.close())
            window.connect("close-request", lambda *_a: False)
            window.present()
        except Exception as e:
            self.logger.error(f"Error showing saved settings notice: {e}")

    def create_systemd_service(self):
        try:
            # Check systemd compatibility before proceeding
            if not self.systemd_compatible:
                self.logger.error("Cannot create systemd service: systemd not compatible")
                self.show_systemd_incompatible_dialog()
                self.revert_checkbutton_state()
                self.update_checkbutton_sensitivity()
                return

            self.load_applied_settings()
            command = self.install_boot_files_command(self.applied_settings, start=True)
            if not command:
                raise Exception("No settings to apply on boot")

            # Define success and failure callbacks
            def success_callback():
                self.logger.info("Systemd service created and started.")
                self.global_state.previous_boot_checkbutton_state = True
                self.update_checkbutton_sensitivity()
                self.created_systemd_info_window()

            def failure_callback(error):
                if error == 'canceled':
                    self.logger.info("User canceled to create systemd service.")
                    self.revert_checkbutton_state()
                    self.update_checkbutton_sensitivity()
                else:
                    self.logger.error(f"Failed to create systemd service: {error}")
                    self.revert_checkbutton_state()
                    self.update_checkbutton_sensitivity()

            # Run the combined command with elevated privileges
            self.privileged_actions.run_pkexec_command(command, success_callback=success_callback, failure_callback=failure_callback)

        except Exception as e:
            self.logger.error(f"Error creating systemd service: {e}")
            self.revert_checkbutton_state()
            self.update_checkbutton_sensitivity()

    def remove_systemd_service(self):
        try:
            # Check systemd compatibility before proceeding
            if not self.systemd_compatible:
                self.logger.error("Cannot remove systemd service: systemd not compatible")
                self.revert_checkbutton_state()
                self.update_checkbutton_sensitivity()
                return

            command = (
                'systemctl stop linuxvitals.service && '
                'systemctl disable linuxvitals.service && '
                f'rm {self.APPLY_SCRIPT_PATH} && '
                f'rm {self.SERVICE_PATH} && '
                'systemctl daemon-reload')

            # Define success and failure callbacks
            def success_callback():
                self.logger.info("Systemd service removed.")
                self.global_state.previous_boot_checkbutton_state = False
                self.settings_applied_on_boot = False
                self.update_checkbutton_sensitivity()
                self.removed_systemd_info_window()

            def failure_callback(error):
                if error == 'canceled':
                    self.logger.info("User canceled to remove systemd service.")
                    self.revert_checkbutton_state()
                    self.update_checkbutton_sensitivity()
                else:
                    self.logger.error(f"Failed to remove systemd service: {error}")
                    self.revert_checkbutton_state()
                    self.update_checkbutton_sensitivity()

            # Run the command with elevated privileges
            self.privileged_actions.run_pkexec_command(command, success_callback=success_callback, failure_callback=failure_callback)

        except Exception as e:
            self.logger.error(f"Error removing systemd service: {e}")
            self.revert_checkbutton_state()
            self.update_checkbutton_sensitivity()

    def show_systemd_incompatible_dialog(self):
        """Show a dialog explaining why Apply On Boot is not available"""
        try:
            info_window = self.widget_factory.create_window("System Incompatible", self.settings_window, 400, 100)
            info_box = self.widget_factory.create_box(info_window)
            info_label = self.widget_factory.create_label(
                info_box,
                "Apply On Boot is not available on this system.\n\n"
                "This feature requires systemd, but your system is using\n"
                "a different init system (such as OpenRC, SysV init, etc.).\n\n"
                "You will need to manually apply your settings after each reboot.",
                margin_start=10, margin_end=10, margin_top=10, margin_bottom=10)

            def on_destroy(widget):
                info_window.close()

            info_button = self.widget_factory.create_button(
                info_box, "OK", margin_start=175, margin_end=175, margin_bottom=10)
            info_button.connect("clicked", on_destroy)
            info_window.connect("close-request", on_destroy)

            info_window.present()
        except Exception as e:
            self.logger.error(f"Error showing systemd incompatible dialog: {e}")

    def created_systemd_info_window(self):
        # Show the information dialog for successfully creating the systemd service and script
        try:
            info_window = self.widget_factory.create_window("Information", self.settings_window, 300, 50)
            info_box = self.widget_factory.create_box(info_window)
            info_label = self.widget_factory.create_label(
                info_box,
                "Successfully created systemd service and script",
                margin_start=10, margin_end=10, margin_top=10, margin_bottom=10)

            def on_destroy(widget):
                info_window.close()

            info_button = self.widget_factory.create_button(
                info_box, "OK", margin_start=86, margin_end=86, margin_bottom=10)
            info_button.connect("clicked", on_destroy)
            info_window.connect("close-request", on_destroy)

            info_window.present()
        except Exception as e:
            self.logger.error(f"Error showing created systemd service info window: {e}")

    def removed_systemd_info_window(self):
        # Show the information dialog for successfully removing the systemd service and script
        try:
            info_window = self.widget_factory.create_window("Information", self.settings_window, 300, 50)
            info_box = self.widget_factory.create_box(info_window)
            info_label = self.widget_factory.create_label(
                info_box,
                "Successfully removed systemd service and script",
                margin_start=10, margin_end=10, margin_top=10, margin_bottom=10)

            def on_destroy(widget):
                info_window.close()

            info_button = self.widget_factory.create_button(
                info_box, "OK", margin_start=89, margin_end=89, margin_bottom=10)
            info_button.connect("clicked", on_destroy)
            info_window.connect("close-request", on_destroy)

            info_window.present()
        except Exception as e:
            self.logger.error(f"Error showing removed systemd service info window: {e}")

    def parse_cpu_info(self, cpuinfo_file):
        """Parse CPU info to get physical cores count - needed for PBO"""
        try:
            physical_cores = 1  # Default fallback
            with open(cpuinfo_file, 'r') as file:
                for line in file:
                    if line.startswith('cpu cores'):
                        physical_cores = int(line.split(':')[1].strip())
                        break
            return None, None, physical_cores
        except Exception as e:
            self.logger.error(f"Error parsing CPU info: {e}")
            return None, None, 1