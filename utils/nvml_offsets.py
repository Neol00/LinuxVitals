#!/usr/bin/env python3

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

"""NVIDIA core / memory clock offsets through NVML (no X server needed).

Reading the offsets and their ranges works as any user; setting them
requires root, so LinuxVitals runs this file through pkexec (and from the
Apply on Boot script):

    python3 -I nvml_offsets.py --gpu <GPU UUID or PCI bus id> [--core MHz] [--memory MHz]

Uses nvmlDeviceGetClockOffsets / nvmlDeviceSetClockOffsets (drivers 555
and later), else the older nvmlDevice{Get,Set}{GpcClk,MemClk}VfOffset.
Offsets are set for performance state 0; the driver applies them to the
whole voltage/frequency curve. This file only uses the standard library,
since it runs as root.
"""

import argparse
import ctypes
import sys

NVML_SUCCESS = 0
NVML_ERROR_NOT_SUPPORTED = 3
NVML_ERROR_FUNCTION_NOT_FOUND = 13
NVML_ERROR_ARGUMENT_VERSION_MISMATCH = 25

NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_MEM = 2
NVML_PSTATE_0 = 0
NVML_FEATURE_ENABLED = 1


class ClockOffset(ctypes.Structure):
    """nvmlClockOffset_v1_t"""
    _fields_ = [('version', ctypes.c_uint),
                ('type', ctypes.c_int),          # nvmlClockType_t
                ('pstate', ctypes.c_int),        # nvmlPstates_t
                ('clockOffsetMHz', ctypes.c_int),
                ('minClockOffsetMHz', ctypes.c_int),
                ('maxClockOffsetMHz', ctypes.c_int)]


# NVML_STRUCT_VERSION(ClockOffset, 1): sizeof(struct) | (1 << 24)
CLOCK_OFFSET_V1 = ctypes.sizeof(ClockOffset) | (1 << 24)

# key -> (clock type for the new API, name used by the older API)
CLOCKS = {'core': (NVML_CLOCK_GRAPHICS, 'GpcClk'),
          'memory': (NVML_CLOCK_MEM, 'MemClk')}


def _fn(lib, name):
    try:
        return getattr(lib, name)
    except AttributeError:
        return None   # older driver without this function


def error_string(lib, code: int) -> str:
    fn = _fn(lib, 'nvmlErrorString')
    if fn:
        fn.restype = ctypes.c_char_p
        text = fn(code)
        if text:
            return f"{text.decode(errors='replace')} (NVML error {code})"
    return f"NVML error {code}"


def read_offsets(lib, handle) -> dict:
    """{'core'/'memory': (current, min, max)} for the clocks NVML reports"""
    result = {}
    get_new = _fn(lib, 'nvmlDeviceGetClockOffsets')
    for key, (clock_type, old_name) in CLOCKS.items():
        if get_new:
            info = ClockOffset(version=CLOCK_OFFSET_V1, type=clock_type, pstate=NVML_PSTATE_0)
            if get_new(handle, ctypes.byref(info)) == NVML_SUCCESS:
                result[key] = (info.clockOffsetMHz, info.minClockOffsetMHz, info.maxClockOffsetMHz)
                continue
        get_cur = _fn(lib, f'nvmlDeviceGet{old_name}VfOffset')
        get_range = _fn(lib, f'nvmlDeviceGet{old_name}MinMaxVfOffset')
        if get_cur and get_range:
            cur, low, high = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
            if (get_cur(handle, ctypes.byref(cur)) == NVML_SUCCESS
                    and get_range(handle, ctypes.byref(low), ctypes.byref(high)) == NVML_SUCCESS):
                result[key] = (cur.value, low.value, high.value)
    return result


def set_offset(lib, handle, key: str, mhz: int):
    """Set one offset (root only). Returns None, or an error message."""
    clock_type, old_name = CLOCKS[key]
    set_new = _fn(lib, 'nvmlDeviceSetClockOffsets')
    if set_new:
        info = ClockOffset(version=CLOCK_OFFSET_V1, type=clock_type, pstate=NVML_PSTATE_0,
                           clockOffsetMHz=int(mhz))
        ret = set_new(handle, ctypes.byref(info))
        if ret == NVML_SUCCESS:
            return None
        if ret not in (NVML_ERROR_NOT_SUPPORTED, NVML_ERROR_FUNCTION_NOT_FOUND,
                       NVML_ERROR_ARGUMENT_VERSION_MISMATCH):
            return error_string(lib, ret)
    set_old = _fn(lib, f'nvmlDeviceSet{old_name}VfOffset')
    if set_old:
        ret = set_old(handle, ctypes.c_int(int(mhz)))
        return None if ret == NVML_SUCCESS else error_string(lib, ret)
    return "this driver has no NVML clock offset functions"


def _handle(lib, gpu: str):
    handle = ctypes.c_void_p()
    if gpu.startswith('GPU-'):
        ret = lib.nvmlDeviceGetHandleByUUID(gpu.encode(), ctypes.byref(handle))
    else:
        ret = lib.nvmlDeviceGetHandleByPciBusId_v2(gpu.encode(), ctypes.byref(handle))
    if ret != NVML_SUCCESS:
        raise RuntimeError(f"GPU {gpu} not found: {error_string(lib, ret)}")
    return handle


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Set NVIDIA clock offsets through NVML (root).")
    parser.add_argument('--gpu', required=True, help="GPU UUID (GPU-...) or PCI bus id")
    parser.add_argument('--core', type=int, help="core clock offset, MHz")
    parser.add_argument('--memory', type=int, help="memory clock offset, MHz")
    args = parser.parse_args(argv)
    values = {k: v for k, v in (('core', args.core), ('memory', args.memory)) if v is not None}
    if not values:
        parser.error("nothing to set")

    try:
        lib = ctypes.CDLL('libnvidia-ml.so.1')
    except OSError as e:
        print(f"Cannot load NVML: {e}", file=sys.stderr)
        return 1
    ret = lib.nvmlInit_v2()
    if ret != NVML_SUCCESS:
        print(f"NVML init failed: {error_string(lib, ret)}", file=sys.stderr)
        return 1
    try:
        handle = _handle(lib, args.gpu)
        ranges = read_offsets(lib, handle)
        for key, mhz in values.items():
            if key not in ranges:
                print(f"{key} clock offset is not supported on this GPU", file=sys.stderr)
                return 1
            _cur, low, high = ranges[key]
            if not low <= mhz <= high:
                print(f"{key} offset {mhz} MHz is outside {low}..{high} MHz", file=sys.stderr)
                return 1

        # Without persistence mode the driver drops its settings as soon as
        # no program has the GPU open
        set_pm = _fn(lib, 'nvmlDeviceSetPersistenceMode')
        if set_pm and set_pm(handle, NVML_FEATURE_ENABLED) != NVML_SUCCESS:
            print("Warning: could not enable persistence mode", file=sys.stderr)

        failed = False
        for key, mhz in values.items():
            error = set_offset(lib, handle, key, mhz)
            if error:
                print(f"Setting the {key} clock offset failed: {error}", file=sys.stderr)
                failed = True
        return 1 if failed else 0
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        lib.nvmlShutdown()


if __name__ == '__main__':
    sys.exit(main())
