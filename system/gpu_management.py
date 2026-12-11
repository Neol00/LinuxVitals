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

"""GPU discovery, monitoring and clock control.

GPUs are found by scanning, not by a list of known paths:

  1. /sys/class/drm/card*      DRM devices that have a render node
                               (display-only controllers have none)
  2. /sys/class/misc/mali*     Arm's out-of-tree Mali driver (kbase), not DRM
  3. /sys/bus/pci/devices/*    NVIDIA proprietary driver without a DRM node
  4. /sys/class/devfreq/*      platform GPUs known only by their devfreq

Every entry is keyed by the real path of its device, so a GPU reached
through several of these (a DRM card with a devfreq, say) is one GPU.

Then, for each GPU, every metric takes the first source that exists:

  load     kbase utilisation, amdgpu gpu_busy_percent, NVML,
           DRM fdinfo (per-client engine time in /proc/*/fdinfo; works for
           amdgpu, i915, xe, panfrost, panthor, msm, v3d, etnaviv, ...)
  clock    Sky1 perf level, amdgpu pp_dpm_sclk, i915 gt_act_freq_mhz,
           xe act_freq, devfreq cur_freq, NVML
  temp     Sky1 sensors, the device's hwmon, NVML, a thermal zone or
           hwmon named like "gpu"
  memory   amdgpu VRAM, kbase memory_used, NVML
  control  Sky1 perf level, amdgpu DPM level mask, i915/xe max frequency,
           nvidia-smi locked clocks, devfreq max_freq
"""

import ctypes
import glob
import os
import re
import shlex
import shutil
import time
from typing import Callable, Dict, List, Optional, Tuple

from gi.repository import Gtk

from system.memory_management import MemoryGraphArea


def _read(path: str) -> Optional[str]:
    try:
        with open(path, 'r') as f:
            return f.read().strip()
    except (OSError, ValueError):
        return None


def _read_int(path: str) -> Optional[int]:
    text = _read(path)
    if text is None:
        return None
    try:
        return int(text.split()[0], 0)
    except (ValueError, IndexError):
        return None


def _q(path: str) -> str:
    return shlex.quote(path)


def _write_cmd(value, path: str) -> str:
    """Shell command writing value to a sysfs file (path is not quoted)."""
    return f"echo {_q(str(value))} > {path}"


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------

PCI_VENDORS = {
    0x1002: "AMD", 0x10de: "NVIDIA", 0x8086: "Intel", 0x1af4: "Virtio",
    0x15ad: "VMware", 0x1234: "QEMU", 0x1a03: "ASPEED", 0x5143: "Qualcomm",
    0x1ed5: "Moore Threads", 0x0731: "Jingjia", 0x1d17: "Zhaoxin",
}

DRIVER_VENDORS = {
    'panfrost': "Arm Mali", 'panthor': "Arm Mali", 'lima': "Arm Mali",
    'mali': "Arm Mali", 'mali_kbase': "Arm Mali", 'msm': "Qualcomm Adreno",
    'msm_dpu': "Qualcomm Adreno", 'etnaviv': "Vivante", 'v3d': "Broadcom V3D",
    'vc4': "Broadcom VideoCore", 'powervr': "Imagination PowerVR",
    'asahi': "Apple AGX", 'virtio_gpu': "Virtio GPU", 'virtio-pci': "Virtio GPU",
    'tegra': "NVIDIA Tegra", 'host1x': "NVIDIA Tegra",
}

# Drivers that publish per-engine busy time in DRM fdinfo
FDINFO_DRIVERS = {'amdgpu', 'i915', 'xe', 'panfrost', 'panthor', 'msm', 'v3d',
                  'etnaviv', 'lima', 'asahi', 'powervr', 'nouveau', 'nvidia'}

_pci_ids_cache: Optional[Dict[Tuple[int, Optional[int]], str]] = None


def _pci_name(vendor: int, device: int) -> Optional[str]:
    """Device name from the system's pci.ids, if one is installed."""
    global _pci_ids_cache
    if _pci_ids_cache is None:
        _pci_ids_cache = {}
        for path in ('/usr/share/hwdata/pci.ids', '/usr/share/misc/pci.ids',
                     '/usr/share/pci.ids'):
            try:
                f = open(path, 'r', encoding='utf-8', errors='replace')
            except OSError:
                continue
            with f:
                cur_vendor = None
                for line in f:
                    if line.startswith('C '):
                        break  # device classes follow; no more vendors
                    if not line.strip() or line.startswith('#'):
                        continue
                    if not line.startswith('\t'):
                        try:
                            cur_vendor = int(line[:4], 16)
                        except ValueError:
                            cur_vendor = None
                        if cur_vendor in PCI_VENDORS:
                            _pci_ids_cache[(cur_vendor, None)] = line[4:].strip()
                    elif cur_vendor in PCI_VENDORS and not line.startswith('\t\t'):
                        try:
                            _pci_ids_cache[(cur_vendor, int(line[1:5], 16))] = line[5:].strip()
                        except ValueError:
                            pass
            break
    name = _pci_ids_cache.get((vendor, device))
    if not name:
        return None
    # "Navi 21 [Radeon RX 6800/6800 XT / 6900 XT]" -> the marketing name
    m = re.search(r'\[([^\]]+)\]\s*$', name)
    return m.group(1) if m else name


def _pretty_name(dev: str, driver: str) -> str:
    product = _read(os.path.join(dev, 'product_name'))  # amdgpu, some boards
    vendor = _read_int(os.path.join(dev, 'vendor'))
    device = _read_int(os.path.join(dev, 'device'))
    if vendor is not None and device is not None:  # PCI
        vname = PCI_VENDORS.get(vendor, f"{vendor:04x}")
        if product:
            return f"{vname} {product}"
        pname = _pci_name(vendor, device)
        if pname:
            return pname if pname.startswith(vname) else f"{vname} {pname}"
        return f"{vname} GPU {device:04x}"
    vname = DRIVER_VENDORS.get(driver)
    if vname:
        return vname if driver in ('virtio_gpu',) else f"{vname} ({driver})"
    return f"GPU ({driver or os.path.basename(dev)})"


def _driver_of(dev: str) -> str:
    link = os.path.join(dev, 'driver')
    return os.path.basename(os.path.realpath(link)) if os.path.exists(link) else ''


# ---------------------------------------------------------------------------
# NVIDIA (NVML through ctypes: the proprietary driver has no sysfs counters)
# ---------------------------------------------------------------------------

class _NvmlUtil(ctypes.Structure):
    _fields_ = [('gpu', ctypes.c_uint), ('memory', ctypes.c_uint)]


class _NvmlMemory(ctypes.Structure):
    _fields_ = [('total', ctypes.c_ulonglong), ('free', ctypes.c_ulonglong),
                ('used', ctypes.c_ulonglong)]


class NVML:
    CLOCK_GRAPHICS = 0
    TEMPERATURE_GPU = 0

    def __init__(self, logger):
        self.lib = None
        try:
            lib = ctypes.CDLL('libnvidia-ml.so.1')
            if lib.nvmlInit_v2() == 0:
                self.lib = lib
        except (OSError, AttributeError) as e:
            logger.info(f"NVML not available, NVIDIA GPUs get sysfs data only: {e}")

    def handle(self, pci_slot: str):
        if not self.lib:
            return None
        h = ctypes.c_void_p()
        if self.lib.nvmlDeviceGetHandleByPciBusId_v2(pci_slot.encode(), ctypes.byref(h)) != 0:
            return None
        return h

    def name(self, h) -> Optional[str]:
        buf = ctypes.create_string_buffer(96)
        if self.lib.nvmlDeviceGetName(h, buf, 96) == 0:
            return buf.value.decode(errors='replace')
        return None

    def _uint(self, fn, h, *args) -> Optional[int]:
        val = ctypes.c_uint()
        return val.value if fn(h, *args, ctypes.byref(val)) == 0 else None

    def load(self, h) -> Optional[float]:
        u = _NvmlUtil()
        return float(u.gpu) if self.lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u)) == 0 else None

    def clock(self, h) -> Optional[int]:
        return self._uint(self.lib.nvmlDeviceGetClockInfo, h, self.CLOCK_GRAPHICS)

    def max_clock(self, h) -> Optional[int]:
        return self._uint(self.lib.nvmlDeviceGetMaxClockInfo, h, self.CLOCK_GRAPHICS)

    def temp(self, h) -> Optional[float]:
        t = self._uint(self.lib.nvmlDeviceGetTemperature, h, self.TEMPERATURE_GPU)
        return float(t) if t is not None else None

    def memory(self, h) -> Optional[Tuple[int, int]]:
        m = _NvmlMemory()
        return (m.used, m.total) if self.lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m)) == 0 else None

    def uuid(self, h) -> Optional[str]:
        buf = ctypes.create_string_buffer(96)
        if self.lib.nvmlDeviceGetUUID(h, buf, 96) == 0:
            return buf.value.decode(errors='replace')
        return None

    def _clock_list(self, fn, h, *args) -> List[int]:
        count = ctypes.c_uint(0)
        fn(h, *args, ctypes.byref(count), None)        # asks for the size
        if not count.value:
            return []
        arr = (ctypes.c_uint * count.value)()
        if fn(h, *args, ctypes.byref(count), arr) != 0:
            return []
        return list(arr[:count.value])

    def supported_graphics_clocks(self, h) -> List[int]:
        """Graphics clocks (MHz) supported at the highest memory clock."""
        mem = self._clock_list(self.lib.nvmlDeviceGetSupportedMemoryClocks, h)
        if not mem:
            return []
        return self._clock_list(self.lib.nvmlDeviceGetSupportedGraphicsClocks,
                                h, ctypes.c_uint(max(mem)))


# ---------------------------------------------------------------------------
# Clock control
# ---------------------------------------------------------------------------

class ClockControl:
    """A sysfs way of changing a GPU's clock. Commands run as root, and
    use real device paths, so they stay valid in the Apply on Boot script."""

    description = "Maximum clock"
    can_reset = True

    def __init__(self, levels: List[int]):
        self.levels = sorted(set(levels))  # MHz

    def _check(self, mhz: int):
        if mhz not in self.levels:
            raise ValueError(f"{mhz} MHz is not an offered level")

    def set_commands(self, mhz: int) -> List[str]:
        raise NotImplementedError

    def reset_commands(self) -> List[str]:
        raise NotImplementedError

    def status(self) -> Optional[str]:
        return None


class SkyPerfLevelControl(ClockControl):
    """CIX Sky1 kbase: fixed level for SCMI perf domains 0 (core) and 1 (shader stacks)."""

    description = "Core and shader stack clock"
    can_reset = False
    PERF_DOMAINS = (0, 1)

    def __init__(self, dev: str, levels: List[int]):
        super().__init__(levels)
        self.path = os.path.join(os.path.realpath(dev), 'sky1_gpu_perf_level')

    def set_commands(self, mhz):
        self._check(mhz)
        return [_write_cmd(f"{d}:{int(mhz)}", _q(self.path)) for d in self.PERF_DOMAINS]


class DevfreqControl(ClockControl):
    def __init__(self, devfreq: str):
        self.df = os.path.realpath(devfreq)
        self._hz: Dict[int, int] = {}
        for tok in (_read(os.path.join(self.df, 'available_frequencies')) or '').split():
            if tok.isdigit():
                self._hz[int(tok) // 1_000_000] = int(tok)
        super().__init__(list(self._hz))

    def set_commands(self, mhz):
        self._check(mhz)
        return [_write_cmd(self._hz[mhz], _q(os.path.join(self.df, 'max_freq')))]

    def reset_commands(self):
        return [_write_cmd(max(self._hz.values()), _q(os.path.join(self.df, 'max_freq')))]

    def status(self):
        hz = _read_int(os.path.join(self.df, 'max_freq'))
        gov = _read(os.path.join(self.df, 'governor'))
        limit = "none" if hz is None or hz >= max(self._hz.values()) else f"{hz // 1_000_000} MHz"
        return f"Limit: {limit}" + (f", governor: {gov}" if gov else "")


class AmdgpuControl(ClockControl):
    """Allow only the DPM shader clock levels at or below the chosen clock."""

    def __init__(self, dev: str, sclk_levels: List[Tuple[int, int]]):
        self.dev = os.path.realpath(dev)
        self.sclk = sclk_levels  # (index, MHz)
        super().__init__([mhz for _, mhz in sclk_levels])

    def set_commands(self, mhz):
        self._check(mhz)
        idx = " ".join(str(i) for i, m in self.sclk if m <= mhz)
        return [_write_cmd('manual', _q(os.path.join(self.dev, 'power_dpm_force_performance_level'))),
                _write_cmd(idx, _q(os.path.join(self.dev, 'pp_dpm_sclk')))]

    def reset_commands(self):
        return [_write_cmd('auto', _q(os.path.join(self.dev, 'power_dpm_force_performance_level')))]

    def status(self):
        lvl = _read(os.path.join(self.dev, 'power_dpm_force_performance_level'))
        return f"Performance level: {lvl}" if lvl else None


class IntelControl(ClockControl):
    """i915 (gt_*_freq_mhz) and xe (freq0/*_freq) maximum frequency."""

    def __init__(self, min_file: str, max_file: str, rpn: int, rp0: int, shell_dir: str):
        self.min_file, self.max_file = min_file, max_file   # for reading
        self.shell_min = f"{shell_dir}/{os.path.basename(min_file)}"
        self.shell_max = f"{shell_dir}/{os.path.basename(max_file)}"
        self.rpn, self.rp0 = rpn, rp0
        step = 50 if (rp0 - rpn) / 50 <= 24 else 100
        super().__init__(list(range(rpn, rp0, step)) + [rp0])

    def _write_all(self, value, shell_path) -> str:
        if '*' in shell_path:  # card number isn't stable across boots
            return f"for f in {shell_path}; do echo {int(value)} > \"$f\"; done"
        return _write_cmd(int(value), shell_path)

    def set_commands(self, mhz):
        self._check(mhz)
        # The kernel refuses a max below min, so lower min first
        return [self._write_all(self.rpn, self.shell_min), self._write_all(mhz, self.shell_max)]

    def reset_commands(self):
        return [self._write_all(self.rpn, self.shell_min), self._write_all(self.rp0, self.shell_max)]

    def status(self):
        mx = _read_int(self.max_file)
        return f"Limit: {'none' if mx is None or mx >= self.rp0 else f'{mx} MHz'}"


class NvidiaSmiControl(ClockControl):
    """NVIDIA proprietary driver: lock the graphics clock range with nvidia-smi.

    The driver has no sysfs knob for this. Persistence mode is enabled with
    the lock, as the driver otherwise forgets the lock (and every other
    setting) as soon as no program has the GPU open."""

    MAX_ENTRIES = 24

    def __init__(self, smi: str, target: str, clocks: List[int]):
        self.smi, self.target = smi, target   # target: GPU UUID (or PCI bus id)
        self.lowest = min(clocks)
        clocks = sorted(set(clocks))
        # NVML lists clocks in ~15 MHz steps: offer a readable subset
        step = max(1, -(-len(clocks) // self.MAX_ENTRIES))
        offered = clocks[::step]
        if offered[-1] != clocks[-1]:
            offered.append(clocks[-1])
        super().__init__(offered)

    def _smi(self, *args) -> str:
        return " ".join([_q(self.smi), '-i', _q(self.target), *args])

    def set_commands(self, mhz):
        self._check(mhz)
        return [self._smi('-pm', '1'), self._smi('-lgc', f"{self.lowest},{int(mhz)}")]

    def reset_commands(self):
        return [self._smi('-rgc')]


# ---------------------------------------------------------------------------
# DRM fdinfo: per-client engine usage, the driver-neutral load source
# ---------------------------------------------------------------------------

class DrmFdinfoSampler:
    """Measures GPU load from /proc/<pid>/fdinfo of DRM file descriptors.

    Only processes this user may inspect are counted (all of them as root).
    The fd list is rescanned every RESCAN_EVERY samples; in between only
    the fdinfo of known DRM fds is read, which is cheap."""

    RESCAN_EVERY = 5

    def __init__(self, nodes: Dict[str, 'GPUDevice']):
        self.nodes = nodes            # 'renderD128' / 'card1' -> GPU
        self.fds: List[Tuple[str, 'GPUDevice']] = []
        self.prev: Dict[Tuple[int, str], Dict[Tuple[str, str], int]] = {}
        self.prev_time: Optional[int] = None
        self.tick = 0

    def _rescan(self):
        fds = []
        for pid in os.listdir('/proc'):
            if not pid.isdigit():
                continue
            fd_dir = f'/proc/{pid}/fd'
            try:
                names = os.listdir(fd_dir)
            except OSError:
                continue
            for fd in names:
                try:
                    target = os.readlink(f'{fd_dir}/{fd}')
                except OSError:
                    continue
                if target.startswith('/dev/dri/'):
                    gpu = self.nodes.get(target[9:])
                    if gpu:
                        fds.append((f'/proc/{pid}/fdinfo/{fd}', gpu))
        self.fds = fds

    @staticmethod
    def parse(text: str) -> Tuple[Optional[str], Dict[Tuple[str, str], int]]:
        """(client id, {(kind, engine): value}); kind is ns, cap, cyc or tot."""
        client = None
        vals: Dict[Tuple[str, str], int] = {}
        for line in text.splitlines():
            key, _, rest = line.partition(':')
            rest = rest.strip()
            if key == 'drm-client-id':
                client = rest
            elif key.startswith('drm-engine-capacity-'):
                vals[('cap', key[20:])] = int(rest.split()[0])
            elif key.startswith('drm-engine-'):
                vals[('ns', key[11:])] = int(rest.split()[0])
            elif key.startswith('drm-total-cycles-'):
                vals[('tot', key[17:])] = int(rest.split()[0])
            elif key.startswith('drm-cycles-'):
                vals[('cyc', key[11:])] = int(rest.split()[0])
        return client, vals

    def sample(self) -> Dict['GPUDevice', float]:
        if self.tick % self.RESCAN_EVERY == 0:
            self._rescan()
        self.tick += 1

        now = time.monotonic_ns()
        cur: Dict[Tuple[int, str], Dict[Tuple[str, str], int]] = {}
        gpu_of: Dict[int, 'GPUDevice'] = {}
        for path, gpu in self.fds:
            text = _read(path)
            if not text:
                continue
            try:
                client, vals = self.parse(text)
            except (ValueError, IndexError):
                continue
            if client is not None and vals:
                cur[(id(gpu), client)] = vals   # dup'd fds share a client id
                gpu_of[id(gpu)] = gpu

        result: Dict['GPUDevice', float] = {}
        if self.prev_time is not None and now > self.prev_time:
            wall = now - self.prev_time
            busy: Dict[int, Dict[str, float]] = {}  # gpu -> engine -> busy fraction
            cycles: Dict[int, Dict[str, List[int]]] = {}  # gpu -> engine -> [cyc, tot]
            for key, vals in cur.items():
                old = self.prev.get(key)
                if old is None:
                    continue  # new client: no baseline yet
                g = key[0]
                for (kind, eng), v in vals.items():
                    d = v - old.get((kind, eng), v)
                    if d < 0:
                        continue
                    if kind == 'ns':
                        cap = vals.get(('cap', eng), 1) or 1
                        busy.setdefault(g, {}).setdefault(eng, 0.0)
                        busy[g][eng] += d / (wall * cap)
                    elif kind == 'cyc':
                        cycles.setdefault(g, {}).setdefault(eng, [0, 0])[0] += d
                    elif kind == 'tot':
                        c = cycles.setdefault(g, {}).setdefault(eng, [0, 0])
                        c[1] = max(c[1], d)   # same GPU clock for every client
            for g, gpu in gpu_of.items():
                fracs = list(busy.get(g, {}).values())
                fracs += [c / t for c, t in cycles.get(g, {}).values() if t > 0]
                # Load of the busiest engine, like intel_gpu_top and nvtop
                result[gpu] = 100 * max(0.0, min(1.0, max(fracs, default=0.0)))
        self.prev, self.prev_time = cur, now
        return result


# ---------------------------------------------------------------------------
# GPU
# ---------------------------------------------------------------------------

class GPUDevice:
    """One GPU: the sources picked for it at detection, and its latest readings."""

    # Read slow sources (e.g. SCMI-backed temperature) every N updates
    SLOW_POLL_EVERY = 5

    def __init__(self, dev: str, driver: str):
        self.dev = dev                                   # real sysfs device path
        self.driver = driver
        self.key = re.sub(r'[^a-z0-9]+', '_', os.path.basename(dev).lower()).strip('_')
        self.name = _pretty_name(dev, driver)
        self.nodes: List[str] = []                       # e.g. card1, renderD128

        self.load_src: Optional[Callable[[], Optional[float]]] = None
        self.clock_src: Optional[Callable[[], Optional[int]]] = None
        self.temp_src: Optional[Callable[[], Optional[float]]] = None
        self.temp_slow = False
        self.mem_src: Optional[Callable[[], Optional[Tuple[int, Optional[int]]]]] = None
        self.policy_src: Optional[Callable[[], Optional[str]]] = None
        self.uses_fdinfo = False
        self.control: Optional[ClockControl] = None
        self.sources: Dict[str, str] = {}                # metric -> source, for the log

        self.load: Optional[float] = None                # percent
        self.clock_mhz: Optional[int] = None
        self.max_clock_mhz: Optional[int] = None
        self.temp_c: Optional[float] = None
        self.extra: str = ""
        self._tick = 0

        # GUI widgets (set by MonitorTabManager / main window)
        self.graph = None
        self.header_label = None
        self.value_label = None
        self.details_label = None
        self.clock_dropdown = None
        self.current_clock_label = None

    def offer(self, metric: str, source: str, fn, slow=False):
        """Use fn for metric unless an earlier (preferred) source was found."""
        attr = f'{metric}_src'
        if getattr(self, attr) is None:
            setattr(self, attr, fn)
            self.sources[metric] = source
            if metric == 'temp':
                self.temp_slow = slow

    def offer_control(self, source: str, control: ClockControl):
        if self.control is None and control.levels:
            self.control = control
            self.sources['control'] = source
            if self.max_clock_mhz is None:
                self.max_clock_mhz = max(control.levels)

    @property
    def has_data(self) -> bool:
        return any((self.load_src, self.clock_src, self.temp_src, self.mem_src,
                    self.control, self.uses_fdinfo))

    def read_clock(self) -> Optional[int]:
        try:
            return self.clock_src() if self.clock_src else None
        except Exception:
            return None

    def update(self, fdinfo_load: Optional[float] = None):
        self.load = self.load_src() if self.load_src else fdinfo_load
        self.clock_mhz = self.read_clock()
        if self.temp_src and (not self.temp_slow or self._tick % self.SLOW_POLL_EVERY == 0):
            self.temp_c = self.temp_src()
        if self._tick % self.SLOW_POLL_EVERY == 0:
            parts = []
            mem = self.mem_src() if self.mem_src else None
            if mem:
                used, total = mem
                parts.append(f"Memory: {used / 2**30:.1f} / {total / 2**30:.1f} GB" if total
                             else f"Memory: {used / 2**20:.0f} MB")
            policy = self.policy_src() if self.policy_src else None
            if policy:
                parts.append(f"Policy: {policy}")
            self.extra = "\n".join(parts)
        self._tick += 1

    def graph_fraction(self) -> float:
        """Value plotted: load if known, else clock relative to max clock."""
        if self.load is not None:
            return max(0.0, min(1.0, self.load / 100))
        if self.clock_mhz and self.max_clock_mhz:
            return max(0.0, min(1.0, self.clock_mhz / self.max_clock_mhz))
        return 0.0


# ---- per-source probes: each looks for its files and offers what it finds ----

def _probe_kbase(gpu: GPUDevice):
    dev = gpu.dev
    info = _read(os.path.join(dev, 'gpuinfo'))
    if info:
        # "Mali-G720-Immortalis 10 cores r0p0 0x0C080700" -> drop revision/id
        gpu.name = re.sub(r'\s+r\d+p\d+\b.*$', '', info)

    clocks_file = os.path.join(dev, 'sky1_gpu_clocks')
    perf_file = os.path.join(dev, 'sky1_gpu_perf_level')
    if os.path.exists(clocks_file):
        text = _read(clocks_file) or ''
        common = None
        for dom in SkyPerfLevelControl.PERF_DOMAINS:
            m = re.search(rf'^perf domain {dom} levels.*?\n(.*?)(?=^perf domain|\Z)',
                          text, re.S | re.M)
            levels = set()
            if m:
                levels = {int(row.split()[1]) for row in m.group(1).splitlines()
                          if re.match(r'\s*\d+\s+\d+', row)}
            common = levels if common is None else common & levels
        if os.path.exists(perf_file) and common:
            gpu.offer_control('sky1_gpu_perf_level', SkyPerfLevelControl(dev, sorted(common)))

        def sky1_temp():
            t = _read(clocks_file) or ''
            temps = [int(v) for v in re.findall(r'^sensor .*?:\s*(-?\d+)\s*\(raw\)', t, re.M)]
            return float(max(temps)) if temps else None
        # each read is a burst of SCMI mailbox calls: poll slowly
        gpu.offer('temp', 'sky1_gpu_clocks', sky1_temp, slow=True)

    util = os.path.join(dev, 'utilisation')
    if os.path.exists(util):
        gpu.offer('load', 'utilisation', lambda: _as_float(_read_int(util)))

    mem = os.path.join(dev, 'memory_used')
    if os.path.exists(mem):
        gpu.offer('mem', 'memory_used', lambda: (_read_int(mem) or 0, None))

    def policy():
        m = re.search(r'\[(\S+)\]', _read(os.path.join(dev, 'power_policy')) or '')
        return m.group(1) if m else None
    gpu.policy_src = policy


def _probe_sky1_clock(gpu: GPUDevice):
    """Sky1 reports its level as the clock when there's no devfreq."""
    perf_file = os.path.join(gpu.dev, 'sky1_gpu_perf_level')
    if os.path.exists(perf_file):
        gpu.offer('clock', 'sky1_gpu_perf_level', lambda: _read_int(perf_file))


def _as_float(v):
    return float(v) if v is not None else None


def _parse_sclk(dev) -> List[Tuple[int, int, bool]]:
    out = []
    for line in (_read(os.path.join(dev, 'pp_dpm_sclk')) or '').splitlines():
        m = re.match(r'\s*(\d+):\s*(\d+)\s*[Mm]hz(.*)', line)
        if m:
            out.append((int(m.group(1)), int(m.group(2)), '*' in m.group(3)))
    return out


def _probe_amdgpu(gpu: GPUDevice):
    dev = gpu.dev
    busy = os.path.join(dev, 'gpu_busy_percent')
    if os.path.exists(busy):
        gpu.offer('load', 'gpu_busy_percent', lambda: _as_float(_read_int(busy)))
    sclk = _parse_sclk(dev)
    if sclk:
        def amd_clock():
            return next((mhz for _, mhz, cur in _parse_sclk(dev) if cur), None)
        gpu.offer('clock', 'pp_dpm_sclk', amd_clock)
        gpu.max_clock_mhz = max(mhz for _, mhz, _ in sclk)
        if os.path.exists(os.path.join(dev, 'power_dpm_force_performance_level')):
            gpu.offer_control('amdgpu DPM', AmdgpuControl(dev, [(i, m) for i, m, _ in sclk]))
    used = os.path.join(dev, 'mem_info_vram_used')
    total = os.path.join(dev, 'mem_info_vram_total')
    if os.path.exists(used):
        gpu.offer('mem', 'mem_info_vram', lambda: (_read_int(used) or 0, _read_int(total)))


def _probe_intel(gpu: GPUDevice, card_dir: str):
    # i915: files live in the card directory
    act = os.path.join(card_dir, 'gt_act_freq_mhz')
    if os.path.exists(act):
        gpu.offer('clock', 'gt_act_freq_mhz', lambda: _read_int(act))
        rp0 = _read_int(os.path.join(card_dir, 'gt_RP0_freq_mhz'))
        rpn = _read_int(os.path.join(card_dir, 'gt_RPn_freq_mhz'))
        if rp0 and rpn is not None and rp0 > rpn:
            gpu.max_clock_mhz = rp0
            gpu.offer_control('i915 gt_max_freq_mhz', IntelControl(
                os.path.join(card_dir, 'gt_min_freq_mhz'), os.path.join(card_dir, 'gt_max_freq_mhz'),
                rpn, rp0, f"{_q(gpu.dev)}/drm/card*"))
    # xe: per tile and GT; the first GT is the render GT
    for fdir in sorted(glob.glob(os.path.join(gpu.dev, 'tile*', 'gt*', 'freq0'))):
        act = os.path.join(fdir, 'act_freq')
        if not os.path.exists(act):
            continue
        gpu.offer('clock', 'xe act_freq', lambda a=act: _read_int(a))
        rp0 = _read_int(os.path.join(fdir, 'rp0_freq'))
        rpn = _read_int(os.path.join(fdir, 'rpn_freq'))
        if rp0 and rpn is not None and rp0 > rpn:
            gpu.max_clock_mhz = gpu.max_clock_mhz or rp0
            gpu.offer_control('xe max_freq', IntelControl(
                os.path.join(fdir, 'min_freq'), os.path.join(fdir, 'max_freq'), rpn, rp0, _q(fdir)))
        break


def _devfreq_of(dev: str) -> Optional[str]:
    for df in glob.glob(os.path.join(dev, 'devfreq', '*')):
        return df
    for df in glob.glob('/sys/class/devfreq/*'):
        if os.path.realpath(os.path.join(df, 'device')) == dev:
            return df
    return None


def _probe_devfreq(gpu: GPUDevice):
    df = _devfreq_of(gpu.dev)
    if not df:
        return
    cur = os.path.join(df, 'cur_freq')
    gpu.offer('clock', 'devfreq', lambda: (_read_int(cur) or 0) // 1_000_000 or None)
    hz = _read_int(os.path.join(df, 'max_freq'))
    ctl = DevfreqControl(df)
    if ctl.levels:
        gpu.max_clock_mhz = gpu.max_clock_mhz or max(ctl.levels)
        gpu.offer_control('devfreq max_freq', ctl)
    elif hz:
        gpu.max_clock_mhz = gpu.max_clock_mhz or hz // 1_000_000


def _probe_hwmon(gpu: GPUDevice):
    for hw in sorted(glob.glob(os.path.join(gpu.dev, 'hwmon', 'hwmon*'))):
        # amdgpu: temp1 edge, temp2 junction; nouveau/xe: temp1
        for f in ('temp1_input', 'temp2_input'):
            path = os.path.join(hw, f)
            if os.path.exists(path):
                gpu.offer('temp', f'hwmon {os.path.basename(hw)}',
                          lambda p=path: _milli(_read_int(p)))
                return


def _milli(v):
    return v / 1000 if v is not None else None


def _probe_nvml(gpu: GPUDevice, nvml: Optional[NVML]):
    if not nvml or not nvml.lib:
        return
    h = nvml.handle(os.path.basename(gpu.dev))
    if h is None:
        return
    gpu.name = nvml.name(h) or gpu.name
    gpu.offer('load', 'NVML', lambda: nvml.load(h))
    gpu.offer('clock', 'NVML', lambda: nvml.clock(h))
    gpu.offer('temp', 'NVML', lambda: nvml.temp(h))
    gpu.offer('mem', 'NVML', lambda: nvml.memory(h))
    gpu.max_clock_mhz = gpu.max_clock_mhz or nvml.max_clock(h)

    smi = shutil.which('nvidia-smi', path=os.environ.get('PATH', '') + ':/usr/bin:/usr/sbin:/bin')
    clocks = nvml.supported_graphics_clocks(h)
    if smi and clocks:
        target = nvml.uuid(h) or os.path.basename(gpu.dev)
        gpu.offer_control('nvidia-smi -lgc', NvidiaSmiControl(os.path.realpath(smi), target, clocks))


def _named_gpu_sensors() -> List[Tuple[str, str]]:
    """(source, file) of thermal zones / hwmon chips whose name says GPU."""
    found = []
    for tz in sorted(glob.glob('/sys/class/thermal/thermal_zone*')):
        if 'gpu' in (_read(os.path.join(tz, 'type')) or '').lower():
            found.append((f"thermal {_read(os.path.join(tz, 'type'))}", os.path.join(tz, 'temp')))
    for hw in sorted(glob.glob('/sys/class/hwmon/hwmon*')):
        if 'gpu' in (_read(os.path.join(hw, 'name')) or '').lower():
            path = os.path.join(hw, 'temp1_input')
            if os.path.exists(path):
                found.append((f"hwmon {_read(os.path.join(hw, 'name'))}", path))
    return found


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

class GPUManager:
    def __init__(self, logger, config_manager=None, privileged_actions=None, settings_applier=None):
        self.logger = logger
        self.config_manager = config_manager
        self.privileged_actions = privileged_actions
        self.settings_applier = settings_applier
        self.fdinfo: Optional[DrmFdinfoSampler] = None
        self.gpus: List[GPUDevice] = []
        try:
            self.gpus = self._detect()
        except Exception as e:
            self.logger.error(f"Error detecting GPUs: {e}")
        for gpu in self.gpus:
            src = ", ".join(f"{k}={v}" for k, v in gpu.sources.items())
            self.logger.info(f"Detected GPU: {gpu.name} [{gpu.driver or 'no driver'}, "
                             f"{gpu.key}] {src}")

    # ---- detection ----

    def _detect(self) -> List[GPUDevice]:
        found: Dict[str, GPUDevice] = {}   # real device path -> GPU
        cards: Dict[str, str] = {}         # real device path -> card dir

        def get(dev_link) -> GPUDevice:
            dev = os.path.realpath(dev_link)
            if dev not in found:
                found[dev] = GPUDevice(dev, _driver_of(dev))
            return found[dev]

        # 1. DRM devices that can render
        for card in sorted(glob.glob('/sys/class/drm/card[0-9]*')):
            if '-' in os.path.basename(card):
                continue  # connector, not a card
            dev_link = os.path.join(card, 'device')
            nodes = [os.path.basename(n) for n in glob.glob(os.path.join(dev_link, 'drm', '*'))]
            if not any(n.startswith('renderD') for n in nodes):
                continue  # display controller only
            gpu = get(dev_link)
            gpu.nodes = nodes
            cards[gpu.dev] = card

        # 2. Arm Mali kbase (misc device)
        for misc in sorted(glob.glob('/sys/class/misc/mali*')):
            dev_link = os.path.join(misc, 'device')
            if os.path.exists(os.path.join(dev_link, 'gpuinfo')):
                get(dev_link)

        # 3. NVIDIA proprietary without nvidia-drm
        for pci in sorted(glob.glob('/sys/bus/pci/devices/*')):
            cls = _read_int(os.path.join(pci, 'class')) or 0
            if cls >> 16 == 0x03 and _driver_of(pci) == 'nvidia':
                get(pci)

        # 4. Platform GPUs only visible through devfreq
        for df in sorted(glob.glob('/sys/class/devfreq/*')):
            dev = os.path.realpath(os.path.join(df, 'device'))
            compat = (_read(os.path.join(dev, 'of_node', 'compatible')) or '').lower()
            if dev not in found and ('gpu' in os.path.basename(df).lower() or 'gpu' in compat
                                     or 'mali' in compat or 'adreno' in compat):
                get(os.path.join(df, 'device'))

        nvml = None
        if any(g.driver == 'nvidia' for g in found.values()):
            nvml = NVML(self.logger)

        named_sensors = _named_gpu_sensors()
        gpus = []
        for dev, gpu in found.items():
            # Order inside each metric = preference
            if os.path.exists(os.path.join(dev, 'gpuinfo')):
                _probe_kbase(gpu)
            if gpu.driver == 'amdgpu':
                _probe_amdgpu(gpu)
            if dev in cards:
                _probe_intel(gpu, cards[dev])
            _probe_nvml(gpu, nvml)
            _probe_devfreq(gpu)
            _probe_sky1_clock(gpu)
            _probe_hwmon(gpu)
            if gpu.nodes and gpu.load_src is None and gpu.driver in FDINFO_DRIVERS:
                gpu.uses_fdinfo = True
                gpu.sources['load'] = 'DRM fdinfo'
            gpus.append(gpu)

        # A sensor named "gpu" belongs to the integrated GPU, if it is the only one
        platform = [g for g in gpus if g.temp_src is None and '/pci' not in g.dev]
        if len(platform) == 1 and named_sensors:
            source, path = named_sensors[0]
            platform[0].offer('temp', source, lambda p=path: _milli(_read_int(p)))

        # Hide devices we can say nothing about (e.g. a virtual GPU)
        gpus = [g for g in gpus if g.has_data]

        # Tell same-named GPUs apart
        names: Dict[str, int] = {}
        for g in gpus:
            names[g.name] = names.get(g.name, 0) + 1
        seen: Dict[str, int] = {}
        for g in gpus:
            if names[g.name] > 1:
                seen[g.name] = seen.get(g.name, 0) + 1
                g.name = f"{g.name} #{seen[g.name]}"

        node_map = {n: g for g in gpus if g.uses_fdinfo for n in g.nodes}
        if node_map:
            self.fdinfo = DrmFdinfoSampler(node_map)
        return gpus

    # ---- monitoring ----

    def update_gpu_info(self):
        fd_loads = {}
        if self.fdinfo:
            try:
                fd_loads = self.fdinfo.sample()
            except Exception as e:
                self.logger.error(f"Error sampling DRM fdinfo: {e}")
        for gpu in self.gpus:
            try:
                gpu.update(fd_loads.get(gpu))
            except Exception as e:
                self.logger.error(f"Error updating GPU {gpu.name}: {e}")

    def update_gpu_gui(self):
        for gpu in self.gpus:
            try:
                if gpu.graph:
                    gpu.graph.update(gpu.graph_fraction())

                if gpu.value_label:
                    if gpu.load is not None:
                        gpu.value_label.set_text(f"{gpu.load:.0f}%")
                    elif gpu.clock_mhz is not None:
                        gpu.value_label.set_text(f"{gpu.clock_mhz} MHz")
                    else:
                        gpu.value_label.set_text("N/A")

                if gpu.details_label:
                    parts = []
                    if gpu.load is not None and gpu.clock_mhz is not None:
                        parts.append(f"Clock: {gpu.clock_mhz} MHz")
                    elif gpu.load is None and gpu.clock_mhz is not None:
                        parts.append("Load: N/A (graph shows clock)")
                    elif gpu.load is None:
                        parts.append("Load: N/A")
                    if gpu.temp_c is not None:
                        parts.append(f"Temp: {gpu.temp_c:.0f} °C")
                    if gpu.extra:
                        parts.append(gpu.extra)
                    gpu.details_label.set_text("\n".join(parts))
            except Exception as e:
                self.logger.error(f"Error updating GPU GUI for {gpu.name}: {e}")

    def get_update_interval_ms(self) -> int:
        try:
            if self.config_manager:
                interval = float(self.config_manager.get_setting('Settings', 'update_interval', '1.0'))
                return int(interval * 1000)
        except Exception as e:
            self.logger.error(f"Error getting update interval: {e}")
        return 1000

    # ---- clock control ----

    DEFAULT_ITEM = "Default (no limit)"

    def controllable_gpus(self) -> List[GPUDevice]:
        return [g for g in self.gpus if g.control]

    def clock_dropdown_values(self, gpu: GPUDevice) -> List[str]:
        values = ["Select GPU Clock"]
        if gpu.control.can_reset:
            values.append(self.DEFAULT_ITEM)
        return values + [f"{mhz} MHz" for mhz in gpu.control.levels]

    def update_current_clock_labels(self):
        for gpu in self.controllable_gpus():
            if not gpu.current_clock_label:
                continue
            mhz = gpu.read_clock()
            text = f"Current GPU clock: {mhz} MHz" if mhz is not None else "Current GPU clock: N/A"
            try:
                status = gpu.control.status()
            except Exception:
                status = None
            gpu.current_clock_label.set_text(f"{text}\n{status}" if status else text)

    def set_gpu_clock(self, gpu: GPUDevice, dropdown):
        """Dropdown handler: limit (or, on Sky1, set) the clock of one GPU."""
        if not gpu.control or not self.privileged_actions:
            return
        item = dropdown.get_selected_item()
        text = item.get_string() if item else None
        try:
            if text == self.DEFAULT_ITEM:
                mhz = None
                commands = gpu.control.reset_commands()
            elif text and text.endswith(" MHz"):
                mhz = int(text.split()[0])
                commands = gpu.control.set_commands(mhz)
            else:
                return  # placeholder
        except ValueError as e:
            self.logger.error(f"Invalid GPU clock selection {text!r}: {e}")
            return

        dropdown.set_sensitive(False)
        what = f"{mhz} MHz" if mhz is not None else "default"

        def on_success():
            self.logger.info(f"{gpu.name}: GPU clock set to {what}")
            dropdown.set_sensitive(True)
            self.update_current_clock_labels()
            if self.settings_applier:
                self.settings_applier.set_gpu_clock_setting(gpu.key, mhz)

        def on_failure(error):
            if error == 'canceled':
                self.logger.info("User canceled the GPU clock pkexec prompt.")
            else:
                self.logger.error(f"Failed to set GPU clock: {error}")
            dropdown.set_selected(0)
            dropdown.set_sensitive(True)
            self.update_current_clock_labels()

        self.logger.info(f"{gpu.name}: setting GPU clock to {what}")
        self.privileged_actions.run_pkexec_command(
            " && ".join(commands), success_callback=on_success, failure_callback=on_failure)

    LEGACY_KEY = 'legacy'  # the single "gpu_clock" setting of earlier versions (Sky1)

    def boot_commands(self, clocks: Dict[str, int]) -> List[str]:
        """Commands for the Apply on Boot script, from {gpu key: MHz}."""
        commands = []
        by_key = {g.key: g for g in self.controllable_gpus()}
        for key, mhz in clocks.items():
            gpu = by_key.get(key)
            if key == self.LEGACY_KEY:
                gpu = next((g for g in by_key.values()
                            if isinstance(g.control, SkyPerfLevelControl)), None)
            if not gpu:
                self.logger.error(f"Not applying GPU clock on boot: no GPU {key!r}")
                continue
            try:
                commands.extend(gpu.control.set_commands(int(mhz)))
            except ValueError as e:
                self.logger.error(f"Not applying GPU clock on boot for {gpu.name}: {e}")
        return commands


class GPUGraphArea(MemoryGraphArea):
    """Usage graph in the memory-graph style, green."""

    def __init__(self):
        super().__init__(graph_type="gpu")

    def get_theme_colors(self):
        colors = super().get_theme_colors()
        is_light = colors['background'][0] > 0.5
        graph = (0.2, 0.6, 0.3) if is_light else (0.4, 0.9, 0.5)
        colors['graph'] = graph
        colors['tint'] = (*graph, 0.2)
        return colors
