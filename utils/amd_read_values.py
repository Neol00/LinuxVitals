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

"""Read the current AMD SMU values that need root, in one go (one pkexec
prompt): the power limits from the PM table and the curve offsets the SMU
can report. Only reads; nothing is sent that changes anything.

    python3 -I amd_read_values.py
prints {"power": {...}, "offsets": {...}} as one line of JSON.
"""

import json
import os
import sys

try:
    from utils import amd_curve_optimizer, amd_power_limits
except ImportError:   # run as a script (python -I), from the utils folder
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import amd_curve_optimizer
    import amd_power_limits


def read_all(smu=None, cpuinfo='/proc/cpuinfo') -> dict:
    return {'power': amd_power_limits.read_limits(smu, cpuinfo),
            'offsets': amd_curve_optimizer.read_offsets(smu, cpuinfo)}


if __name__ == '__main__':
    print(json.dumps(read_all()))
