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

"""What kernel and hardware this is, to notice when either changed.

kernel:   kernel release and build, CPU frequency driver. A change makes
          LinuxVitals search the CPU files again.
hardware: firmware (BIOS) version, board, CPU model and CPU count. A change
          also makes the Apply on Boot script skip applying the saved
          settings, until LinuxVitals has checked them against the new
          hardware.

The hardware values are file contents that the boot script (bash) reads
the same way, see bash_guard().
"""

import os
import shlex

# (path, how to read it). "raw": the text without trailing newlines, like
# bash's $(cat file); "nul": the same with NUL bytes removed (devicetree
# strings); "model": the first "model name" line of /proc/cpuinfo
HARDWARE_ITEMS = [
    ('/sys/class/dmi/id/bios_vendor', 'raw'),
    ('/sys/class/dmi/id/bios_version', 'raw'),
    ('/sys/class/dmi/id/bios_date', 'raw'),
    ('/sys/class/dmi/id/board_vendor', 'raw'),
    ('/sys/class/dmi/id/board_name', 'raw'),
    ('/proc/device-tree/compatible', 'nul'),
    ('/proc/device-tree/model', 'nul'),
    ('/sys/devices/system/cpu/present', 'raw'),
    ('/sys/devices/system/cpu/possible', 'raw'),
    ('/proc/cpuinfo', 'model'),
]


def read_item(path: str, kind: str) -> str:
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except OSError:
        return ''
    text = data.decode('utf-8', errors='replace')
    if kind == 'model':
        return next((line for line in text.splitlines() if line.startswith('model name')), '')
    if kind == 'nul':
        text = text.replace('\x00', '')
    return text.rstrip('\n')


def hardware_fingerprint(extra_items=()) -> dict:
    """{path: value}; extra_items: more (path, kind) pairs, e.g. GPU ids"""
    return {path: read_item(path, kind) for path, kind in list(HARDWARE_ITEMS) + list(extra_items)}


def kernel_fingerprint() -> dict:
    uname = os.uname()
    return {
        'release': uname.release,
        'version': uname.version,   # build number and date: changes on every rebuild
        'cpufreq_driver': read_item('/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver', 'raw'),
    }


def fingerprint() -> dict:
    return {'kernel': kernel_fingerprint(), 'hardware': hardware_fingerprint()}


def cpu_identity() -> str:
    """The CPU model (or the devicetree board on ARM), e.g. to tell whether
    a saved TDP still belongs to this CPU"""
    model = read_item('/proc/cpuinfo', 'model')
    return model or read_item('/proc/device-tree/compatible', 'nul')


def describe_changes(old: dict, new: dict) -> list:
    """Human readable list of what differs between two fingerprints"""
    changes = []
    for part in ('kernel', 'hardware'):
        a, b = old.get(part, {}), new.get(part, {})
        for key in sorted(set(a) | set(b)):
            if a.get(key) != b.get(key):
                changes.append(f"{part} {key}: {a.get(key)!r} -> {b.get(key)!r}")
    return changes


def _bash_read(path: str, kind: str) -> str:
    q = shlex.quote(path)
    if kind == 'model':
        return f"grep -m1 '^model name' {q} 2>/dev/null"
    if kind == 'nul':
        return f"tr -d '\\000' < {q} 2>/dev/null"
    return f"cat {q} 2>/dev/null"


def bash_guard(items, message: str) -> str:
    """Bash lines that exit the script (successfully, logging message) if
    any of the (path, kind) items no longer reads as it does now."""
    lines = ['# Skip applying if the hardware or firmware changed since the',
             '# settings were saved: LinuxVitals checks them first when it starts',
             'lv_hardware_unchanged() {']
    checks = [f'  [ "$({_bash_read(path, kind)})" = {shlex.quote(read_item(path, kind))} ]'
              for path, kind in items]
    lines.append(' &&\n'.join(checks) if checks else '  true')
    lines.append('}')
    lines.append('if ! lv_hardware_unchanged; then')
    lines.append(f'  echo {shlex.quote(message)} >&2')
    lines.append('  exit 0')
    lines.append('fi')
    return '\n'.join(lines)
