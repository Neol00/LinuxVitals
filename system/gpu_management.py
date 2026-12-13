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
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from system.memory_management import MemoryGraphArea
from utils import nvml_offsets
from utils import cpu_file_search as directory_cache

NVML_OFFSETS_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                   'utils', 'nvml_offsets.py')
VULKAN_NAMES_SCRIPT = os.path.join(os.path.dirname(NVML_OFFSETS_SCRIPT), 'vulkan_gpu_names.py')
# GPU names used to have a file of their own; they are in the cache file's 'gpu' section now
OLD_GPU_NAME_CACHE = os.path.join(os.path.expanduser('~'), '.cache', 'LinuxVitals', 'gpu_names.json')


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

# Drivers known to publish per-engine busy time in DRM fdinfo. Other drivers
# are used too when their fdinfo turns out to have the standard keys
FDINFO_DRIVERS = {'amdgpu', 'i915', 'xe', 'panfrost', 'panthor', 'msm', 'v3d',
                  'etnaviv', 'lima', 'asahi', 'powervr', 'nouveau', 'nvidia'}

# Kernel DRM drivers that are not GPU hardware: vgem/vkms are software
# devices, the rest only drive a firmware framebuffer (no render node anyway)
SOFTWARE_DRM_DRIVERS = {'vgem', 'vkms', 'simpledrm', 'ofdrm', 'efidrm', 'vesadrm'}

# Software renderers. Mesa's run in user space and have no device, so they
# can't be found by scanning sysfs; the names are checked as a last guard
SOFTWARE_RENDERER_NAMES = ('llvmpipe', 'softpipe', 'lavapipe', 'swrast', 'software rasterizer')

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


def _gpu_identity(gpu: 'GPUDevice') -> str:
    """What the GPU is, for the name cache: driver, device path and the PCI
    ids or devicetree compatible (so a different card gets a new lookup)"""
    vendor, device = _read(os.path.join(gpu.dev, 'vendor')), _read(os.path.join(gpu.dev, 'device'))
    compat = (_read(os.path.join(gpu.dev, 'of_node', 'compatible')) or '').replace('\0', ' ').strip()
    return f"{gpu.dev}|{gpu.driver}|{vendor}:{device}|{compat}"


def _node_numbers(node: str) -> Optional[Tuple[int, int]]:
    """major:minor of a DRM node, e.g. renderD128 -> (226, 128)"""
    text = _read(f'/sys/class/drm/{node}/dev')
    try:
        major, minor = text.split(':')
        return int(major), int(minor)
    except (AttributeError, ValueError):
        return None


def _clean_vulkan_name(name: str) -> str:
    # "AMD Radeon RX 6800 (RADV NAVI21)" -> "AMD Radeon RX 6800"
    return re.sub(r'\s*\((RADV|LLVM|ACO)\b[^)]*\)\s*$', '', name).strip()


def _vulkan_gpu_names(logger) -> List[dict]:
    """Run utils/vulkan_gpu_names.py in its own process (see there)"""
    try:
        res = subprocess.run([os.path.realpath(sys.executable), '-I', VULKAN_NAMES_SCRIPT],
                             capture_output=True, text=True, timeout=15)
        return json.loads(res.stdout or '[]')
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        logger.info(f"Vulkan GPU name lookup failed: {e}")
        return []


def _apply_vulkan_names(gpus: List['GPUDevice'], logger):
    """Product names from the Vulkan driver, matched to each GPU by its DRM
    node numbers. Kept in a cache file, so the lookup runs only when a GPU
    is new. GPUs named exactly already (NVML, Mali kbase) keep their name."""
    wanted = [g for g in gpus if g.nodes and g.nvml is None
              and not os.path.exists(os.path.join(g.dev, 'gpuinfo'))]
    if not wanted:
        return
    gpu_section = directory_cache.read_section('gpu')
    cache = gpu_section.get('names')
    if not isinstance(cache, dict):
        cache = {}
    if not cache and os.path.exists(OLD_GPU_NAME_CACHE):
        try:
            with open(OLD_GPU_NAME_CACHE) as f:
                cache = {k: v for k, v in json.load(f).items() if isinstance(v, str)}
        except (OSError, ValueError, AttributeError):
            cache = {}

    missing = [g for g in wanted if _gpu_identity(g) not in cache]
    if missing or cache != gpu_section.get('names'):
        found = _vulkan_gpu_names(logger) if missing else []
        by_numbers = {}
        for entry in found:
            for kind in ('render', 'primary'):
                if entry.get(kind):
                    by_numbers[tuple(entry[kind])] = _clean_vulkan_name(entry['name'])
        for g in missing:
            # "" remembers that Vulkan has no name for it, so it isn't asked again
            cache[_gpu_identity(g)] = next(
                (by_numbers[n] for n in map(_node_numbers, g.nodes) if n in by_numbers), "")
        try:
            if directory_cache.write_section('gpu', {**gpu_section, 'names': cache}):
                if os.path.exists(OLD_GPU_NAME_CACHE):
                    os.remove(OLD_GPU_NAME_CACHE)
        except (OSError, ValueError) as e:
            logger.info(f"Cannot save GPU names to the cache file: {e}")

    for g in wanted:
        name = cache.get(_gpu_identity(g))
        if name and not any(n in name.lower() for n in SOFTWARE_RENDERER_NAMES):
            g.name = name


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


def _parse_od_sclk(dev: str) -> Optional[Tuple[int, int, int, int]]:
    """(current min, current max, allowed low, allowed high) MHz of the GPU
    clock from amdgpu's OverDrive file, or None. The kernel only fills the
    file when OverDrive is available (on many GPUs that takes the
    amdgpu.ppfeaturemask boot option); the "OD_RANGE" section is what it
    allows."""
    text = _read(os.path.join(dev, 'pp_od_clk_voltage')) or ''
    cur = re.search(r'^OD_SCLK:\s*\n\s*0:\s*(\d+)\s*[Mm]hz\s*\n\s*1:\s*(\d+)\s*[Mm]hz', text, re.M)
    rng = re.search(r'^OD_RANGE:.*?^SCLK:\s*(\d+)\s*[Mm]hz\s+(\d+)\s*[Mm]hz', text, re.M | re.S)
    if not cur or not rng:
        return None
    lo, hi = int(rng.group(1)), int(rng.group(2))
    return (int(cur.group(1)), int(cur.group(2)), lo, hi) if lo < hi else None


class AmdgpuOdControl(ClockControl):
    """amdgpu OverDrive: maximum GPU clock in MHz steps within the range the
    kernel reports (Documentation/gpu/amdgpu/thermal.rst, pp_od_clk_voltage:
    "s 0 <min>" / "s 1 <max>", "c" to commit, "r" to reset; needs the
    manual performance level). Finer than choosing DPM levels, which on
    integrated GPUs are often just a minimum and a maximum."""

    description = "Maximum clock"

    def __init__(self, dev: str, low: int, high: int):
        self.dev = os.path.realpath(dev)
        self.low, self.high = low, high
        step = 50 if (high - low) / 50 <= 24 else 100
        super().__init__([m for m in range(low - low % step + step, high, step) if m > low] + [high])

    def _files(self):
        return (_q(os.path.join(self.dev, 'power_dpm_force_performance_level')),
                _q(os.path.join(self.dev, 'pp_od_clk_voltage')))

    def set_commands(self, mhz):
        self._check(mhz)
        level, od = self._files()
        # minimum to the lowest allowed first: the kernel refuses a max below the min
        return [_write_cmd('manual', level), _write_cmd(f"s 0 {self.low}", od),
                _write_cmd(f"s 1 {int(mhz)}", od), _write_cmd('c', od)]

    def reset_commands(self):
        level, od = self._files()
        return [_write_cmd('r', od), _write_cmd('c', od), _write_cmd('auto', level)]

    def status(self):
        od = _parse_od_sclk(self.dev)
        lvl = _read(os.path.join(self.dev, 'power_dpm_force_performance_level'))
        text = f"Clock range: {od[0]}-{od[1]} MHz (allowed {od[2]}-{od[3]} MHz)" if od else ""
        return ", ".join(t for t in (text, f"performance level: {lvl}" if lvl else "") if t) or None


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
# Clock offsets (a separate option from the clock limit above)
# ---------------------------------------------------------------------------

class OffsetRange:
    def __init__(self, key: str, label: str, attribute: str, low: int, high: int, value: int):
        self.key = key                # 'core' / 'memory'
        self.label = label
        self.attribute = attribute    # the nvidia-settings attribute that sets it
        self.low, self.high = low, high
        self.value = value            # current offset (MHz)


class ClockOffsets:
    """Core / memory clock offsets of one GPU."""

    lasts = ""            # how long an applied offset lasts, shown in the UI
    boot_capable = False  # can be part of the Apply on Boot script

    def __init__(self, ranges: List[OffsetRange]):
        self.ranges = {r.key: r for r in ranges}

    def boot_command(self, values: Dict[str, int]) -> Optional[str]:
        return None

    def apply(self, values: Dict[str, int], done: Callable[[Optional[str]], None]):
        """Set {key: MHz}; done(error or None) is called on the main loop."""
        raise NotImplementedError


class NvidiaSettingsOffsets(ClockOffsets):
    """NVIDIA proprietary driver: offsets through nvidia-settings.

    Works in an X session (NV-CONTROL) with Coolbits bit 8 set, as the user,
    so no pkexec. Offsets last until the X server stops. Used only when
    NVML can't set offsets."""

    lasts = "Offsets last until the X session ends."

    def __init__(self, binary: str, target: str, ranges: List[OffsetRange]):
        super().__init__(ranges)
        self.binary = binary
        self.target = target          # e.g. 'gpu:0'

    def apply(self, values, done):
        args = [self.binary]
        for key, value in values.items():
            r = self.ranges[key]
            if not r.low <= int(value) <= r.high:
                done(f"{r.label} {value} MHz is outside {r.low}..{r.high} MHz")
                return
            args += ['-a', f"[{self.target}]/{r.attribute}={int(value)}"]

        def worker():
            try:
                res = subprocess.run(args, capture_output=True, text=True, timeout=20)
                out = (res.stdout + res.stderr).strip()
                error = None if res.returncode == 0 and 'ERROR' not in out else (out or f"exit code {res.returncode}")
            except (OSError, subprocess.SubprocessError) as e:
                error = str(e)
            if error is None:
                for key, value in values.items():
                    self.ranges[key].value = int(value)
            GLib.idle_add(lambda: done(error) and False)
        threading.Thread(target=worker, daemon=True).start()


class NvmlOffsets(ClockOffsets):
    """NVIDIA proprietary driver: offsets through NVML, as root (pkexec).
    No X server needed, so this works on Wayland and at boot."""

    lasts = "Offsets last until reboot; use Apply on Boot to keep them."
    boot_capable = True

    def __init__(self, target: str, ranges: List[OffsetRange], privileged_actions, gpu_key: str = ''):
        super().__init__(ranges)
        self.target = target          # GPU UUID, or PCI bus id
        self.gpu_key = gpu_key        # GPUDevice.key, for the saved setting
        self.privileged_actions = privileged_actions

    def _argv(self, values) -> List[str]:
        argv = [os.path.realpath(sys.executable), '-I', NVML_OFFSETS_SCRIPT, '--gpu', self.target]
        for key, value in values.items():
            argv += [f'--{key}', str(int(value))]
        return argv

    def boot_command(self, values):
        return " ".join(_q(a) for a in self._argv(values))

    def apply(self, values, done):
        for key, value in values.items():
            r = self.ranges[key]
            if not r.low <= int(value) <= r.high:
                done(f"{r.label} {value} MHz is outside {r.low}..{r.high} MHz")
                return
        if not self.privileged_actions:
            done("no privileged action runner")
            return

        def success():
            for key, value in values.items():
                self.ranges[key].value = int(value)
            done(None)

        def failure(error):
            done("canceled" if error == 'canceled' else f"nvml_offsets.py failed ({error})")

        boot = {k: r.value for k, r in self.ranges.items()}
        boot.update({k: int(v) for k, v in values.items()})
        self.privileged_actions.run_pkexec_command(
            self._argv(values), success_callback=success, failure_callback=failure,
            boot_settings={"gpu_offsets": {self.gpu_key: boot}})


def _probe_nvml_offsets(gpu: 'GPUDevice', privileged_actions) -> bool:
    """Offer offsets through NVML if the driver reports a usable range"""
    if gpu.nvml is None:
        return False
    nvml, handle = gpu.nvml
    try:
        found = nvml_offsets.read_offsets(nvml.lib, handle)
    except Exception:
        return False
    labels = {'core': "Core clock offset", 'memory': "Memory clock offset"}
    ranges = [OffsetRange(key, labels[key], '', low, high, cur)
              for key, (cur, low, high) in found.items() if low < high]
    if not ranges:
        return False
    target = gpu.nvidia_uuid or os.path.basename(gpu.dev)
    gpu.offsets = NvmlOffsets(target, ranges, privileged_actions, gpu.key)
    gpu.sources['offsets'] = 'NVML ' + ", ".join(f"{r.key} {r.low}..{r.high} MHz" for r in ranges)
    return True


_NV_ATTR_RE = re.compile(r"Attribute '(\w+)' \([^)]*\[gpu:(\d+)\]\)[^:]*:\s*(.*)$")
_NV_RANGE_RE = re.compile(r"in the range (-?\d+) - (-?\d+)")


def _nvidia_settings_query(binary: str, queries: List[str]) -> Dict[Tuple[str, int], dict]:
    """Run one nvidia-settings call with several -q; returns
    {(attribute, gpu index): {'value': str, 'range': (lo, hi) or None, 'writable': bool}}."""
    args = [binary]
    for q in queries:
        args += ['-q', q]
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return {}
    result, cur = {}, None
    for line in res.stdout.splitlines():
        m = _NV_ATTR_RE.search(line)
        if m:
            value = m.group(3).strip()
            if value.endswith('.'):
                value = value[:-1]
            cur = {'value': value, 'range': None, 'writable': True}
            result[(m.group(1), int(m.group(2)))] = cur
            continue
        if cur is None:
            continue
        r = _NV_RANGE_RE.search(line)
        if r:
            cur['range'] = (int(r.group(1)), int(r.group(2)))
        elif 'read-only' in line:
            cur['writable'] = False
    return result


def _coolbits_from_xorg_conf() -> Optional[int]:
    """Coolbits from the X config files, for the log (None if not set)."""
    files = ['/etc/X11/xorg.conf'] + sorted(glob.glob('/etc/X11/xorg.conf.d/*.conf')) \
        + sorted(glob.glob('/usr/share/X11/xorg.conf.d/*.conf'))
    value = None
    for path in files:
        for line in (_read(path) or '').splitlines():
            m = re.match(r'\s*Option\s+"Coolbits"\s+"(\d+)"', line, re.I)
            if m:
                value = int(m.group(1))
    return value


NV_OFFSET_ATTRS = (
    # key, label, attribute for all performance levels, per-level attribute (older drivers)
    ('core', "Core clock offset", 'GPUGraphicsClockOffsetAllPerformanceLevels', 'GPUGraphicsClockOffset'),
    ('memory', "Memory transfer rate offset", 'GPUMemoryTransferRateOffsetAllPerformanceLevels',
     'GPUMemoryTransferRateOffset'),
)


def _probe_nvidia_settings(gpus: List['GPUDevice'], logger):
    """Offer core/memory clock offsets for NVIDIA GPUs where nvidia-settings
    can set them: an X display with NV-CONTROL, Coolbits bit 8 set, and a
    GPU whose offset range is not empty (the driver reports all of this)."""
    if not gpus:
        return
    binary = shutil.which('nvidia-settings')
    if not binary or not os.environ.get('DISPLAY'):
        logger.info("NVIDIA clock offsets unavailable: needs nvidia-settings and an X display")
        return

    # nvidia-settings numbers GPUs its own way: match them by UUID or PCI bus
    count = len(gpus) + 2
    info = _nvidia_settings_query(binary, [f'[gpu:{i}]/{a}' for i in range(count)
                                           for a in ('GpuUUID', 'PCIBus', 'PCIDevice', 'GPUPerfModes')
                                           + tuple(x[2] for x in NV_OFFSET_ATTRS)])
    indices = sorted({i for _, i in info})
    if not indices:
        logger.info("NVIDIA clock offsets unavailable: nvidia-settings found no GPU "
                    "(no NV-CONTROL, e.g. a Wayland session?)")
        return

    def index_for(gpu):
        for i in indices:
            uuid = info.get(('GpuUUID', i), {}).get('value')
            if uuid and gpu.nvidia_uuid and uuid == gpu.nvidia_uuid:
                return i
        m = re.match(r'[0-9a-f]+:([0-9a-f]+):([0-9a-f]+)\.', os.path.basename(gpu.dev))
        if m:
            for i in indices:
                bus = info.get(('PCIBus', i), {}).get('value')
                dev = info.get(('PCIDevice', i), {}).get('value')
                if bus and dev and bus.isdigit() and dev.isdigit() \
                        and int(bus) == int(m.group(1), 16) and int(dev) == int(m.group(2), 16):
                    return i
        if len(gpus) == 1 and len(indices) == 1:
            return indices[0]
        return None

    coolbits = _coolbits_from_xorg_conf()
    for gpu in gpus:
        i = index_for(gpu)
        if i is None:
            logger.info(f"{gpu.name}: no matching nvidia-settings GPU")
            continue

        # Older drivers only have the per-performance-level attributes:
        # offsets apply to the highest level
        level = None
        per_level = {}
        if any(('%s' % x[2], i) not in info for x in NV_OFFSET_ATTRS):
            modes = info.get(('GPUPerfModes', i), {}).get('value', '')
            levels = [int(v) for v in re.findall(r'perf=(\d+)', modes)]
            if levels:
                level = max(levels)
                per_level = _nvidia_settings_query(
                    binary, [f'[gpu:{i}]/{x[3]}[{level}]' for x in NV_OFFSET_ATTRS])

        ranges = []
        for key, label, all_attr, level_attr in NV_OFFSET_ATTRS:
            attr, entry = all_attr, info.get((all_attr, i))
            if entry is None and level is not None:
                attr, entry = f'{level_attr}[{level}]', per_level.get((level_attr, i))
            if not entry or not entry['writable'] or not entry['range']:
                continue
            low, high = entry['range']
            if low >= high:
                continue  # the GPU doesn't allow offsets
            try:
                value = int(entry['value'])
            except ValueError:
                value = 0
            ranges.append(OffsetRange(key, label, attr, low, high, value))

        if ranges:
            gpu.offsets = NvidiaSettingsOffsets(binary, f'gpu:{i}', ranges)
            gpu.sources['offsets'] = 'nvidia-settings ' + ", ".join(
                f"{r.key} {r.low}..{r.high} MHz" for r in ranges)
        else:
            hint = (f"Coolbits in xorg.conf is {coolbits}" if coolbits is not None
                    else "no Coolbits in xorg.conf")
            logger.info(f"{gpu.name}: nvidia-settings offers no writable clock offsets "
                        f"({hint}; offsets need bit 8, e.g. Coolbits \"8\" or \"28\")")


# ---------------------------------------------------------------------------
# DRM fdinfo: per-client engine usage, the driver-neutral load source
# ---------------------------------------------------------------------------

def _drm_client_fds(nodes) -> List[Tuple[str, str]]:
    """(node, fdinfo path) of every open fd on one of the DRM nodes (e.g.
    'renderD128'), in processes this user may inspect."""
    found = []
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
            if target.startswith('/dev/dri/') and target[9:] in nodes:
                found.append((target[9:], f'/proc/{pid}/fdinfo/{fd}'))
    return found


def _fdinfo_reports_usage(paths: List[str]) -> bool:
    """True if a client's fdinfo has the standard GPU usage keys
    (Documentation/gpu/drm-usage-stats.rst), whatever the driver is."""
    for path in paths[:20]:
        for line in (_read(path) or '').splitlines():
            if line.startswith(('drm-engine-', 'drm-cycles-')):
                return True
    return False


class DrmFdinfoSampler:
    """Measures GPU load from /proc/<pid>/fdinfo of DRM file descriptors.

    Only processes this user may inspect are counted (all of them as root).
    The fd list (every fd of every process) is rescanned every RESCAN_SECONDS;
    in between only the fdinfo of known DRM fds is read, which is cheap."""

    RESCAN_SECONDS = 5.0

    def __init__(self, nodes: Dict[str, 'GPUDevice']):
        self.nodes = nodes            # 'renderD128' / 'card1' -> GPU
        self.fds: List[Tuple[str, 'GPUDevice']] = []
        self.prev: Dict[Tuple[int, str], Dict[Tuple[str, str], int]] = {}
        self.prev_time: Optional[int] = None
        self.last_rescan: Optional[float] = None

    def _rescan(self):
        self.fds = [(path, self.nodes[node])
                    for node, path in _drm_client_fds(set(self.nodes))]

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
        # Time based, so a short update interval doesn't rescan more often
        mono = time.monotonic()
        if self.last_rescan is None or mono - self.last_rescan >= self.RESCAN_SECONDS:
            self._rescan()
            self.last_rescan = mono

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
        self.offsets: Optional['ClockOffsets'] = None    # clock offset control, if any
        self.nvidia_uuid: Optional[str] = None
        self.nvml = None                                 # (NVML, device handle)
        self.sources: Dict[str, str] = {}                # metric -> source, for the log

        self.load: Optional[float] = None                # percent
        self.clock_mhz: Optional[int] = None
        self.max_clock_mhz: Optional[int] = None
        self.temp_c: Optional[float] = None
        self.extra: str = ""
        self._tick = 0

        # GUI widgets (set by MonitorTabManager / main window)
        self.offset_scales: Dict[str, Gtk.Scale] = {}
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
        # OverDrive (any MHz in the kernel's range) when the kernel offers
        # it, else the DPM levels
        od = _parse_od_sclk(dev)
        if od:
            gpu.offer_control('amdgpu OverDrive', AmdgpuOdControl(dev, od[2], od[3]))
        if sclk:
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
    gpu.nvidia_uuid = nvml.uuid(h)
    gpu.nvml = (nvml, h)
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
            if _driver_of(os.path.realpath(dev_link)) in SOFTWARE_DRM_DRIVERS:
                continue  # software device, not a GPU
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

        # Which DRM nodes have clients reporting GPU usage in their fdinfo
        node_paths: Dict[str, List[str]] = {}
        for node, path in _drm_client_fds({n for g in found.values() for n in g.nodes}):
            node_paths.setdefault(node, []).append(path)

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
            if gpu.nodes and gpu.load_src is None and (
                    gpu.driver in FDINFO_DRIVERS
                    or _fdinfo_reports_usage([p for n in gpu.nodes for p in node_paths.get(n, [])])):
                gpu.uses_fdinfo = True
                gpu.sources['load'] = 'DRM fdinfo'
            gpus.append(gpu)

        gpus = self._merge_split_platform_gpu(gpus)
        _apply_vulkan_names(gpus, self.logger)

        # Sensors named "gpu" belong to the integrated GPU, if it is the only
        # one; with several (one per GPU cluster), report the hottest
        platform = [g for g in gpus if g.temp_src is None and '/pci' not in g.dev]
        if len(platform) == 1 and named_sensors:
            paths = [path for _, path in named_sensors]
            source = named_sensors[0][0] + (f" (+{len(paths) - 1} more)" if len(paths) > 1 else "")

            def hottest(paths=paths):
                temps = [t for t in (_read_int(p) for p in paths) if t is not None]
                return _milli(max(temps)) if temps else None
            platform[0].offer('temp', source, hottest)

        # Hide devices we can say nothing about (e.g. a virtual GPU) and,
        # as a last guard, anything named like a software renderer
        gpus = [g for g in gpus if g.has_data
                and not any(n in g.name.lower() for n in SOFTWARE_RENDERER_NAMES)]

        # Clock offsets: NVML (works without X, e.g. on Wayland), else
        # nvidia-settings (X11 with Coolbits)
        nvidia = [g for g in gpus if g.driver == 'nvidia']
        _probe_nvidia_settings(
            [g for g in nvidia if not _probe_nvml_offsets(g, self.privileged_actions)], self.logger)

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

    def _merge_split_platform_gpu(self, gpus: List[GPUDevice]) -> List[GPUDevice]:
        """Join a GPU whose render node sits on another device.

        On some SoCs (e.g. Qualcomm msm) the DRM device with the render node
        is the display controller, while the GPU (with its clock and devfreq)
        is a separate device; sysfs has no link between them. If there is
        exactly one platform GPU without a render node and load source, and
        exactly one render node whose device has nothing but fdinfo load,
        they are the same GPU: the render node's load goes to the GPU.
        """
        render_only = [g for g in gpus if g.nodes and g.uses_fdinfo and not any(
            (g.load_src, g.clock_src, g.temp_src, g.mem_src, g.control))]
        nodeless = [g for g in gpus if not g.nodes and g.load_src is None
                    and '/pci' not in g.dev]
        if len(render_only) != 1 or len(nodeless) != 1:
            return gpus
        src, gpu = render_only[0], nodeless[0]
        gpu.nodes = src.nodes
        gpu.uses_fdinfo = True
        gpu.sources['load'] = f"DRM fdinfo ({os.path.basename(src.dev)})"
        return [g for g in gpus if g is not src]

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

    def offset_gpus(self) -> List[GPUDevice]:
        """GPUs with clock offsets (a separate option from the clock limit)"""
        return [g for g in self.gpus if g.offsets]

    def apply_gpu_offsets(self, gpu: GPUDevice, values: Dict[str, int], done: Callable[[Optional[str]], None]):
        def finished(error):
            if error:
                self.logger.error(f"{gpu.name}: setting clock offsets {values} failed: {error}")
            else:
                self.logger.info(f"{gpu.name}: clock offsets set to {values}")
                if gpu.offsets.boot_capable and self.settings_applier:
                    current = {k: r.value for k, r in gpu.offsets.ranges.items()}
                    self.settings_applier.set_gpu_offset_setting(gpu.key, current)
            done(error)
        gpu.offsets.apply(values, finished)

    def _saved_gpu(self, key: str) -> Optional[GPUDevice]:
        if key == self.LEGACY_KEY:
            return next((g for g in self.controllable_gpus()
                         if isinstance(g.control, SkyPerfLevelControl)), None)
        return next((g for g in self.gpus if g.key == key), None)

    def gpu_identity_items(self, keys) -> List[Tuple[str, str]]:
        """(path, kind) of files identifying the GPUs with these keys (PCI ids
        or devicetree compatible), for the Apply on Boot hardware check"""
        items = []
        for key in sorted(keys):
            gpu = self._saved_gpu(key)
            if gpu is None:
                continue
            for name, kind in (('vendor', 'raw'), ('device', 'raw'), ('of_node/compatible', 'nul')):
                path = os.path.join(gpu.dev, name)
                if os.path.exists(path):
                    items.append((path, kind))
        return items

    def invalid_saved_clocks(self, clocks: Dict[str, int]) -> List[Tuple[str, str]]:
        """(key, reason) of saved GPU clocks that can't be applied now"""
        invalid = []
        for key, mhz in clocks.items():
            gpu = self._saved_gpu(key)
            if gpu is None or not gpu.control:
                invalid.append((key, f"GPU clock {mhz} MHz (that GPU has no clock control now)"))
            elif int(mhz) not in gpu.control.levels:
                invalid.append((key, f"GPU clock {mhz} MHz for {gpu.name} (not an offered level now)"))
        return invalid

    def invalid_saved_offsets(self, offsets: Dict[str, Dict[str, int]]) -> List[Tuple[str, str]]:
        """(key, reason) of saved GPU clock offsets that can't be applied now"""
        invalid = []
        for key, values in offsets.items():
            gpu = self._saved_gpu(key)
            text = ", ".join(f"{k} {v:+d} MHz" for k, v in values.items())
            if gpu is None or not gpu.offsets or not gpu.offsets.boot_capable:
                invalid.append((key, f"GPU clock offsets {text} (that GPU has no NVML offsets now)"))
            elif any(k not in gpu.offsets.ranges or not gpu.offsets.ranges[k].low <= v <= gpu.offsets.ranges[k].high
                     for k, v in values.items()):
                invalid.append((key, f"GPU clock offsets {text} for {gpu.name} (outside the allowed range now)"))
        return invalid

    def boot_offset_commands(self, offsets: Dict[str, Dict[str, int]]) -> List[str]:
        """Commands for the Apply on Boot script, from {gpu key: {'core'/'memory': MHz}}"""
        commands = []
        by_key = {g.key: g for g in self.offset_gpus()}
        for key, values in offsets.items():
            gpu = by_key.get(key)
            if not gpu or not gpu.offsets.boot_capable:
                self.logger.error(f"Not applying GPU clock offsets on boot: no NVML GPU {key!r}")
                continue
            values = {k: v for k, v in values.items() if k in gpu.offsets.ranges}
            if values:
                commands.append(gpu.offsets.boot_command(values))
        return commands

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
            " && ".join(commands), success_callback=on_success, failure_callback=on_failure,
            boot_settings={"gpu_clocks": {gpu.key: mhz}})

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
