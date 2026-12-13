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

"""AMD power limits (PPT / STAPM / fast / slow) through the ryzen_smu driver.

All values are in milliwatts. The commands come from projects whose power
limit commands are in wide use, and both agree wherever they overlap:

  RyzenAdj (FlyGoat/RyzenAdj lib/api.c), mobile Ryzen:
    set_stapm_limit  Raven/Picasso/Dali MP1 0x1A; Renoir .. Strix Halo MP1 0x14,
                     "Retry with PSMU" 0x31; Dragon Range/Fire Range MP1 0x4F
    set_fast_limit   Raven/Picasso/Dali MP1 0x1B; Renoir .. Strix Halo MP1 0x15;
                     Dragon Range/Fire Range MP1 0x3E
    set_slow_limit   Raven/Picasso/Dali MP1 0x1C; Renoir .. Strix Halo MP1 0x16;
                     Dragon Range/Fire Range MP1 0x5F
    README           "--stapm-limit ... (mW)", "--fast-limit ... PPT LIMIT FAST (mW)",
                     "--slow-limit ... PPT LIMIT SLOW (mW)"
    PM table         get_stapm_limit 0x0, get_fast_limit 0x8, get_slow_limit 0x10:
                     "offset of first lines are stable across multiple PM Table versions"
  ZenStates-Core (irusanov/ZenStates-Core):
    Settings/APUSettings1.cs   Mp1Smu Stapm/Fast/Slow 0x14/0x15/0x16, Rsmu 0x31/0x32/0x33
    Settings/APUSettings0.cs   Mp1Smu SetStapmLimit 0x1A, Rsmu SetStapmLimit 0x2E
    Settings/Zen2Settings.cs   Rsmu SetFastLimit 0x53, Mp1Smu SetFastLimit 0x3C
    Settings/Zen3Settings.cs   (inherits Zen2) Mp1Smu SetFastLimit 0x3D
    Settings/Zen4Settings.cs   Rsmu SetFastLimit 0x56, SetSlowLimit 0xCB;
                               Mp1Smu Stapm/Fast/Slow 0x4F/0x3E/0x5F (Zen5Settings inherits)
    Commands/SetSmuLimit.cs    argument in mW; desktop CPUs: RSMU first, MP1 if that
                               fails; mobile APUs: MP1 first
  ryzen_smu (amkillam/ryzen_smu):
    docs/rsmu_commands.md      Matisse & Vermeer: SetPPTLimit 0x53, Arg0: mW
                               ("Commands shown to be used in Ryzen Master")
    userspace/monitor_cpu.c    PM table of Matisse starts with PPT_LIMIT (W)

Temperature limit (Tctl, degrees C; RyzenAdj "--tctl-temp ... (degree C)"):
    RyzenAdj set_tctl_temp     Raven/Picasso/Dali MP1 0x1F; Renoir .. Strix Halo MP1 0x19;
                               Dragon Range/Fire Range MP1 0x3F
    ZenStates-Core SetTctlMax  APUSettings0 Mp1 0x1F / Rsmu 0x33; APUSettings1 Mp1 0x19 /
                               Rsmu 0x37; Zen2 Rsmu 0x56 / Mp1 0x3D; Zen3 Mp1 0x3E;
                               Zen4 Rsmu 0x59 / Mp1 0x3F (desktop: RSMU first)
    ryzen_smu rsmu_commands.md Matisse & Vermeer: SetcHTCLimit 0x56, Arg0: C
Power mode (mobile; no argument):
    RyzenAdj set_power_saving / set_max_performance: Raven/Picasso/Dali MP1 0x19 / 0x18,
        Renoir .. Strix Halo MP1 0x12 / 0x11. README: "is set when AC unplugged" /
        "is set when AC plugged in", so the firmware switches it itself on AC changes
    ZenStates-Core SetPowerSavingMode: APUSettings0 Mp1 0x19 / 0x18, APUSettings1 0x12 / 0x11

On desktop Ryzen the "fast limit" is PPT (package power tracking), the limit
the BIOS calls PPT; STAPM and slow limits only matter on mobile chips.
Ryzen 7000/9000 desktop and their HX laptop versions (Dragon Range, Fire
Range) are the same silicon and report the same codename; the model name
("... 7945HX") tells them apart, as Linux doesn't show the package type.

Not supported: families ryzen_smu can't identify (e.g. Mendocino, Krackan),
server and Threadripper parts.

Run as root (pkexec, and the Apply on Boot script):
    python3 -I amd_power_limits.py --ppt 142000
    python3 -I amd_power_limits.py --stapm 25000 --fast 35000 --slow 30000 --tctl 90
    python3 -I amd_power_limits.py --mode power_saving
    python3 -I amd_power_limits.py --read
It prints one line of JSON with the result of each limit.
"""

import argparse
import json
import os
import re
import sys

try:
    from utils import amd_smu
except ImportError:   # run as a script (python -I), from the utils folder
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import amd_smu


class Limit:
    def __init__(self, key, label, attempts, pm_offset=None, unit='mW'):
        self.key = key                # command line option / saved setting key
        self.label = label
        self.attempts = attempts      # [(mailbox, command)], tried in order until one is OK
        self.pm_offset = pm_offset    # PM table offset of this limit (float, W), if known
        self.unit = unit              # 'mW' or 'C'

    def valid(self, value) -> bool:
        return 40 <= value <= 110 if self.unit == 'C' else value > 0

    def describe(self, value) -> str:
        return f"{value} °C" if self.unit == 'C' else f"{value / 1000:g} W"


class PowerFamily:
    def __init__(self, name, kind, limits, source, modes=None):
        self.name = name
        self.kind = kind              # 'desktop' or 'mobile'
        self.limits = limits
        self.source = source
        self.modes = modes or {}      # power mode name -> [(mailbox, command)]


MODE_LABELS = {'power_saving': "Power saving", 'max_performance': "Max performance"}


def _tctl(*attempts):
    return Limit('tctl', "Temperature limit (Tctl)", list(attempts), unit='C')


MP1, RSMU = 'mp1_smu_cmd', 'rsmu_cmd'


def _mobile(name, stapm, fast, slow, tctl, stapm_rsmu=None, fast_rsmu=None, slow_rsmu=None,
            tctl_rsmu=None, modes=None, pm=True, source="RyzenAdj; ZenStates-Core APUSettings"):
    def attempts(mp1, rsmu):
        return [(MP1, mp1)] + ([(RSMU, rsmu)] if rsmu else [])
    return PowerFamily(name, 'mobile', [
        Limit('stapm', "STAPM limit (sustained)", attempts(stapm, stapm_rsmu), 0x0 if pm else None),
        Limit('fast', "Fast limit (PPT fast)", attempts(fast, fast_rsmu), 0x8 if pm else None),
        Limit('slow', "Slow limit (PPT slow)", attempts(slow, slow_rsmu), 0x10 if pm else None),
        _tctl(*attempts(tctl, tctl_rsmu)),
    ], source, modes)


_APU1 = dict(stapm=0x14, fast=0x15, slow=0x16, tctl=0x19, stapm_rsmu=0x31, fast_rsmu=0x32, slow_rsmu=0x33,
             tctl_rsmu=0x37, modes={'power_saving': [(MP1, 0x12)], 'max_performance': [(MP1, 0x11)]})
_APU0 = dict(stapm=0x1A, fast=0x1B, slow=0x1C, tctl=0x1F, stapm_rsmu=0x2E, tctl_rsmu=0x33,
             modes={'power_saving': [(MP1, 0x19)], 'max_performance': [(MP1, 0x18)]})

FAMILIES = {
    # Desktop Ryzen 3000 / 5000: PPT via RSMU 0x53 (ryzen_smu docs, ZenStates), MP1 as fallback
    amd_smu.MATISSE: PowerFamily("Matisse (Ryzen 3000 desktop)", 'desktop', [
        Limit('ppt', "PPT limit", [(RSMU, 0x53), (MP1, 0x3C)], 0x0),
        _tctl((RSMU, 0x56), (MP1, 0x3D))],
        "ryzen_smu rsmu_commands.md; ZenStates-Core Zen2Settings.cs"),
    amd_smu.VERMEER: PowerFamily("Vermeer (Ryzen 5000 desktop)", 'desktop', [
        Limit('ppt', "PPT limit", [(RSMU, 0x53), (MP1, 0x3D)], 0x0),
        _tctl((RSMU, 0x56), (MP1, 0x3E))],
        "ryzen_smu rsmu_commands.md; ZenStates-Core Zen3Settings.cs"),
    # Ryzen 7000 / 9000 desktop: PPT is the fast limit (ZenStates Zen4Settings)
    amd_smu.RAPHAEL: PowerFamily("Raphael (Ryzen 7000 desktop)", 'desktop', [
        Limit('ppt', "PPT limit", [(RSMU, 0x56), (MP1, 0x3E)]),
        _tctl((RSMU, 0x59), (MP1, 0x3F))],
        "ZenStates-Core Zen4Settings.cs; RyzenAdj (same fast limit id on Dragon Range)"),
    amd_smu.GRANITERIDGE: PowerFamily("Granite Ridge (Ryzen 9000 desktop)", 'desktop', [
        Limit('ppt', "PPT limit", [(RSMU, 0x56), (MP1, 0x3E)]),
        _tctl((RSMU, 0x59), (MP1, 0x3F))],
        "ZenStates-Core Zen5Settings.cs; RyzenAdj (same fast limit id on Fire Range)"),
    # Mobile
    amd_smu.RAVENRIDGE: _mobile("Raven Ridge (Ryzen 2000 mobile)", **_APU0),
    amd_smu.PICASSO: _mobile("Picasso (Ryzen 3000 mobile)", **_APU0),
    amd_smu.DALI: _mobile("Dali (Athlon / Ryzen 3 mobile)", **_APU0),
    amd_smu.RENOIR: _mobile("Renoir (Ryzen 4000 mobile)", **_APU1),
    amd_smu.LUCIENNE: _mobile("Lucienne (Ryzen 5000 mobile)", **_APU1),
    amd_smu.CEZANNE: _mobile("Cezanne (Ryzen 5000 mobile / APU)", **_APU1),
    amd_smu.VANGOGH: _mobile("Van Gogh (Steam Deck)", **_APU1),
    amd_smu.REMBRANDT: _mobile("Rembrandt (Ryzen 6000 mobile)", **_APU1),
    amd_smu.PHOENIX: _mobile("Phoenix (Ryzen 7040 mobile)", **_APU1),
    amd_smu.HAWKPOINT: _mobile("Hawk Point (Ryzen 8040 mobile)", **_APU1),
    amd_smu.STRIXPOINT: _mobile("Strix Point (Ryzen AI 300)", **_APU1),
    amd_smu.STRIXHALO: _mobile("Strix Halo (Ryzen AI Max)", **_APU1),
}

# Ryzen 7000 / 9000 HX laptop chips (Dragon Range, Fire Range): RyzenAdj's
# stapm/fast/slow; ZenStates-Core Zen4Settings has the same MP1 ids
_HX = {
    amd_smu.RAPHAEL: _mobile("Dragon Range (Ryzen 7045 HX)", 0x4F, 0x3E, 0x5F, 0x3F, slow_rsmu=0xCB, tctl_rsmu=0x59, pm=False,
                             source="RyzenAdj FAM_DRAGONRANGE; ZenStates-Core Zen4Settings.cs"),
    amd_smu.GRANITERIDGE: _mobile("Fire Range (Ryzen 9055 HX)", 0x4F, 0x3E, 0x5F, 0x3F, slow_rsmu=0xCB, tctl_rsmu=0x59, pm=False,
                                  source="RyzenAdj FAM_FIRERANGE; ZenStates-Core Zen4Settings.cs"),
}
_HX_NAME = re.compile(r'\b\d{4}HX(3D)?\b')


def detect(cpuinfo='/proc/cpuinfo'):
    """(codename, PowerFamily) of this CPU, or (None, None) (works as any user)"""
    codename = amd_smu.codename(cpuinfo)
    if codename in _HX and _HX_NAME.search(amd_smu.cpu_info(cpuinfo)[3]):
        return codename, _HX[codename]
    family = FAMILIES.get(codename)
    return (codename, family) if family else (None, None)


def _send(smu, attempts, value):
    """Try attempts in order until the SMU says OK: (ok, status text, command used)"""
    status_text, used = None, None
    for mailbox, command in attempts:
        if not smu.has_mailbox(mailbox):
            continue
        try:
            status, _ = smu.command(mailbox, command, [int(value)])
        except amd_smu.SmuError as e:
            status_text = str(e)
            continue
        status_text = amd_smu.status_text(status)
        used = f"{'MP1' if mailbox == MP1 else 'RSMU'} 0x{command:02X}"
        if status == amd_smu.SMU_OK:
            return True, status_text, used
    return False, status_text or "no mailbox", used


def _prepare(smu, cpuinfo):
    """(codename, family, smu, error message)"""
    codename, family = detect(cpuinfo)
    if family is None:
        return None, None, None, "This CPU is not one of the families with confirmed power limit commands."
    smu = smu or amd_smu.RyzenSmu()
    if not amd_smu.load_driver(smu.dir):
        return codename, family, None, "The ryzen_smu driver is not loaded."
    problem = amd_smu.check_codename(smu, codename)
    if problem:
        return codename, family, None, f"{problem} ({family.name})"
    return codename, family, smu, None


def apply_limits(values: dict, smu=None, cpuinfo='/proc/cpuinfo', mode=None) -> dict:
    """Set {limit key: value (mW, or °C for tctl)} and/or a power mode; returns a result dict"""
    _codename, family, smu_checked, error = _prepare(smu, cpuinfo)
    if family is None:
        return {'ok': False, 'message': error}
    by_key = {limit.key: limit for limit in family.limits}
    unknown = [k for k in values if k not in by_key]
    if unknown:
        return {'ok': False, 'message': f"{family.name} has no {', '.join(unknown)} limit."}
    bad = [by_key[k].label for k, v in values.items() if not by_key[k].valid(int(v))]
    if bad:
        return {'ok': False, 'message': f"Value out of range for: {', '.join(bad)}."}
    if mode is not None and mode not in family.modes:
        return {'ok': False, 'message': f"{family.name} has no '{mode}' power mode."}
    if error:
        return {'ok': False, 'message': error}
    smu = smu_checked

    results, messages = {}, []
    for key, value in values.items():
        limit = by_key[key]
        ok, status, used = _send(smu, limit.attempts, value)
        entry = {'value': int(value), 'ok': ok, 'status': status, 'command': used, 'readback_w': None}
        if ok and limit.pm_offset is not None:
            watts = smu.pm_table_float(limit.pm_offset)
            if watts is not None and watts == watts:   # not NaN
                entry['readback_w'] = round(watts, 1)
        results[key] = entry

        text = f"{limit.label} {limit.describe(int(value))}: "
        if not ok:
            text += f"not accepted ({status})"
        elif entry['readback_w'] is None:
            text += "accepted by the SMU"
        elif abs(entry['readback_w'] - value / 1000) <= 0.5:
            text += f"accepted, PM table shows {entry['readback_w']:g} W"
        else:
            text += (f"accepted, but the PM table shows {entry['readback_w']:g} W "
                     "(the firmware may cap it)")
        messages.append(text)

    if mode is not None:
        ok, status, used = _send(smu, family.modes[mode], 0)
        results['mode'] = {'value': mode, 'ok': ok, 'status': status, 'command': used}
        messages.append(f"{MODE_LABELS[mode]} mode: " + ("set" if ok else f"not accepted ({status})"))

    return {'ok': all(r['ok'] for r in results.values()), 'family': family.name,
            'limits': results, 'message': "; ".join(messages) + "."}


def read_limits(smu=None, cpuinfo='/proc/cpuinfo') -> dict:
    """Current limits from the PM table, {key: watts or None} (root)"""
    _codename, family, smu, error = _prepare(smu, cpuinfo)
    if error:
        return {'ok': False, 'message': error}
    values = {}
    for limit in family.limits:
        watts = smu.pm_table_float(limit.pm_offset) if limit.pm_offset is not None else None
        values[limit.key] = round(watts, 1) if watts is not None and watts == watts else None
    return {'ok': True, 'family': family.name, 'values': values}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Set AMD power limits (root).")
    for key in ('ppt', 'stapm', 'fast', 'slow'):
        parser.add_argument(f'--{key}', type=int, help=f"{key} limit, mW")
    parser.add_argument('--tctl', type=int, help="temperature limit, degrees C")
    parser.add_argument('--mode', choices=sorted(MODE_LABELS), help="power mode (mobile)")
    parser.add_argument('--read', action='store_true', help="print the current limits from the PM table")
    args = parser.parse_args(argv)
    if args.read:
        result = read_limits()
        print(json.dumps(result))
        return 0 if result['ok'] else 1
    values = {k: v for k, v in vars(args).items() if v is not None and k not in ('mode', 'read')}
    if not values and args.mode is None:
        parser.error("nothing to set")
    result = apply_limits(values, mode=args.mode)
    print(json.dumps(result))
    return 0 if result['ok'] else 1   # not 126/127: pkexec uses those itself


if __name__ == '__main__':
    sys.exit(main())
