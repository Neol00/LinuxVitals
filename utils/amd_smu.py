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

"""Talking to the AMD SMU through the ryzen_smu driver, shared by
amd_curve_optimizer.py and amd_power_limits.py.

ryzen_smu interface (amkillam/ryzen_smu README): smu_args takes 6 32-bit
little-endian words; the *_smu_cmd files take the command id as a binary
value and, when read, give the SMU's result as a 32-bit value; pm_table
holds the SMU's table of readings (on families where the driver knows it).

CPU identification follows ryzen_smu's own smu.c (CPUID family and model
to codename), so the app can tell the family without root; as root the
driver's codename file is checked against it before anything is sent.
Standard library only (this runs as root).
"""

import os
import struct
import subprocess

SMU_DIR = '/sys/kernel/ryzen_smu_drv'

SMU_STATUS = {
    0x00: "waiting", 0x01: "OK", 0xFF: "failed", 0xFE: "unknown command",
    0xFD: "rejected: prerequisite unmet", 0xFC: "rejected: busy", 0xFB: "command timeout",
    0xFA: "invalid argument", 0xF9: "unsupported platform", 0xF8: "insufficient buffer size",
    0xF7: "memory map error", 0xF6: "PCI programming error",
}
SMU_OK = 0x01

# ryzen_smu codename index (smu.h, enum smu_processor_codename)
RENOIR, PICASSO, MATISSE, RAVENRIDGE, RAVENRIDGE2 = 2, 3, 4, 7, 8
REMBRANDT, VERMEER, VANGOGH, CEZANNE, DALI, LUCIENNE = 11, 12, 13, 14, 16, 17
RAPHAEL, PHOENIX, STRIXPOINT, GRANITERIDGE, HAWKPOINT, STRIXHALO = 20, 21, 22, 23, 24, 26

# (CPU family, model) -> codename, as ryzen_smu's smu.c detects them (the
# consumer families; Picasso and Raven Ridge 2 share a model, told apart by
# package type, which needs root: both are accepted from the driver)
CPUID_CODENAMES = {
    (0x17, 0x11): RAVENRIDGE, (0x17, 0x18): PICASSO, (0x17, 0x20): DALI,
    (0x17, 0x60): RENOIR, (0x17, 0x68): LUCIENNE, (0x17, 0x71): MATISSE, (0x17, 0x90): VANGOGH,
    (0x19, 0x20): VERMEER, (0x19, 0x21): VERMEER, (0x19, 0x40): REMBRANDT, (0x19, 0x44): REMBRANDT,
    (0x19, 0x50): CEZANNE, (0x19, 0x61): RAPHAEL, (0x19, 0x74): PHOENIX, (0x19, 0x75): HAWKPOINT,
    (0x1A, 0x24): STRIXPOINT, (0x1A, 0x44): GRANITERIDGE, (0x1A, 0x60): STRIXPOINT, (0x1A, 0x70): STRIXHALO,
}
SAME_COMMANDS = {PICASSO: {PICASSO, RAVENRIDGE2}}


class SmuError(Exception):
    pass


def cpu_info(cpuinfo='/proc/cpuinfo'):
    """(vendor, family, model, model name) of the first CPU"""
    vendor = family = model = name = None
    try:
        with open(cpuinfo) as f:
            for line in f:
                key, _, value = line.partition(':')
                key, value = key.strip(), value.strip()
                if key == 'vendor_id' and vendor is None:
                    vendor = value
                elif key == 'cpu family' and family is None:
                    family = int(value)
                elif key == 'model' and model is None:
                    model = int(value)
                elif key == 'model name' and name is None:
                    name = value
                if not line.strip() and vendor is not None:
                    break
    except (OSError, ValueError):
        pass
    return vendor, family, model, name or ''


def codename(cpuinfo='/proc/cpuinfo'):
    """ryzen_smu codename index of this CPU, or None (works as any user)"""
    vendor, family, model, _name = cpu_info(cpuinfo)
    if vendor != 'AuthenticAMD':
        return None
    return CPUID_CODENAMES.get((family, model))


def driver_loaded(smu_dir=SMU_DIR) -> bool:
    return os.path.isdir(smu_dir)


def load_driver(smu_dir=SMU_DIR) -> bool:
    """As root: load ryzen_smu if it isn't (e.g. early at boot)"""
    if not driver_loaded(smu_dir) and os.geteuid() == 0:
        subprocess.run(['modprobe', 'ryzen_smu'], capture_output=True)
    return driver_loaded(smu_dir)


def status_text(status: int) -> str:
    return SMU_STATUS.get(status, f"0x{status:02X}")


class RyzenSmu:
    """The ryzen_smu sysfs interface (root only)"""

    def __init__(self, smu_dir=SMU_DIR):
        self.dir = smu_dir

    def codename(self):
        try:
            with open(os.path.join(self.dir, 'codename')) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def has_mailbox(self, mailbox: str) -> bool:
        return os.path.exists(os.path.join(self.dir, mailbox))

    def command(self, mailbox: str, command: int, args=(0, 0, 0, 0, 0, 0)):
        """Send a command; returns (status, the 6 argument words after it)"""
        words = list(args) + [0] * (6 - len(args))
        try:
            with open(os.path.join(self.dir, 'smu_args'), 'wb') as f:
                f.write(struct.pack('<6I', *[w & 0xffffffff for w in words]))
            try:
                with open(os.path.join(self.dir, mailbox), 'wb') as f:
                    f.write(struct.pack('<I', command))
            except OSError:
                pass   # the driver may refuse the write when the SMU fails; the status says why
            with open(os.path.join(self.dir, mailbox), 'rb') as f:
                status = struct.unpack('<I', f.read(4).ljust(4, b'\0'))[0]
            with open(os.path.join(self.dir, 'smu_args'), 'rb') as f:
                result = list(struct.unpack('<6I', f.read(24).ljust(24, b'\0')))
        except OSError as e:
            raise SmuError(f"ryzen_smu: {e}")
        return status, result

    def pm_table_float(self, offset: int):
        """A float of the PM table (read fresh from the SMU), or None"""
        try:
            with open(os.path.join(self.dir, 'pm_table'), 'rb') as f:
                data = f.read(offset + 4)
            if len(data) < offset + 4:
                return None
            return struct.unpack_from('<f', data, offset)[0]
        except OSError:
            return None


def check_codename(smu: RyzenSmu, expected: int):
    """None if the driver agrees about the CPU, else the reason not to go on"""
    reported = smu.codename()
    accepted = SAME_COMMANDS.get(expected, {expected})
    if reported is not None and reported not in accepted:
        return f"ryzen_smu reports codename {reported}, expected {expected}; not sending anything."
    return None
