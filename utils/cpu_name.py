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

"""The exact name of the CPU (or SoC), readable as any user.

Sources, in order:
  1. /proc/cpuinfo "model name", when it names the chip (x86 always does;
     on ARM it is either missing or a generic "ARMv8 Processor rev N").
  2. /sys/devices/soc0 (the kernel's SoC bus): family and machine, e.g.
     "Snapdragon" + "X1E80100".
  3. The SoC entry of the device tree's compatible list, e.g.
     "rockchip,rk3588" -> "Rockchip RK3588".
"""

import os
import re

# Device-tree vendor prefixes (Documentation/devicetree/bindings/vendor-prefixes.yaml)
DT_VENDORS = {
    'qcom': 'Qualcomm', 'mediatek': 'MediaTek', 'rockchip': 'Rockchip', 'allwinner': 'Allwinner',
    'brcm': 'Broadcom', 'amlogic': 'Amlogic', 'nvidia': 'NVIDIA', 'samsung': 'Samsung',
    'apple': 'Apple', 'fsl': 'NXP', 'nxp': 'NXP', 'ti': 'Texas Instruments', 'renesas': 'Renesas',
    'hisilicon': 'HiSilicon', 'marvell': 'Marvell', 'xlnx': 'Xilinx', 'starfive': 'StarFive',
    'sophgo': 'Sophgo', 'thead': 'T-Head', 'spacemit': 'SpacemiT', 'sifive': 'SiFive',
    'unisoc': 'Unisoc', 'sprd': 'Unisoc', 'google': 'Google', 'mstar': 'MStar', 'ampere': 'Ampere',
}

# Snapdragon X: the kernel's machine "X1E80100" is sold as "X Elite X1E-80-100"
SNAPDRAGON_X_TIERS = {'X1E': 'X Elite', 'X1P': 'X Plus'}


def _read(path):
    try:
        with open(path, 'rb') as f:
            return f.read().replace(b'\0', b' ').decode(errors='replace').strip()
    except OSError:
        return ''


def _cpuinfo_model(cpuinfo):
    """'model name' (or 'Processor' on old ARM kernels), if it names the chip"""
    text = _read(cpuinfo)
    for key in ('model name', 'Processor', 'cpu model'):
        match = re.search(rf'^{key}\s*:\s*(.+)$', text, re.M)
        if match:
            name = match.group(1).strip()
            if name and not re.match(r'ARMv\d|ARM Processor|Unknown', name, re.I):
                return re.sub(r'\s+', ' ', name)
    return None


def _snapdragon(machine):
    match = re.fullmatch(r'(X\d[A-Z])(\d{2})(\d{3})', machine)
    if not match:
        return f"Snapdragon {machine}"
    series, *numbers = match.groups()
    tier = SNAPDRAGON_X_TIERS.get(series)
    model = '-'.join([series] + numbers)
    return f"Snapdragon {tier} {model}" if tier else f"Snapdragon {model}"


def _soc_bus(soc_dir):
    family = _read(os.path.join(soc_dir, 'family'))
    machine = _read(os.path.join(soc_dir, 'machine'))
    if not machine or machine.lower().startswith('jep106'):
        return None
    if family == 'Snapdragon':
        return _snapdragon(machine)
    if family and not family.lower().startswith('jep106') and family.lower() not in machine.lower():
        return f"{family} {machine}"
    return machine


def _device_tree(compatible):
    """The SoC is the last (most generic) entry of the board's compatible list"""
    entries = _read(compatible).split()
    if not entries:
        return None
    vendor, _, chip = entries[-1].partition(',')
    if not chip:
        return None
    return f"{DT_VENDORS.get(vendor, vendor.capitalize())} {chip.upper()}"


def exact_cpu_name(cpuinfo='/proc/cpuinfo', soc_dir='/sys/devices/soc0',
                   compatible='/sys/firmware/devicetree/base/compatible'):
    """The CPU's exact name, or None when no source names it"""
    return _cpuinfo_model(cpuinfo) or _soc_bus(soc_dir) or _device_tree(compatible)
