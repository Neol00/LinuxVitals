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

"""AMD Curve Optimizer, all cores, through the ryzen_smu driver.

AMD doesn't document the SMU commands; everything here is taken from
projects whose commands are confirmed to work on real hardware, and only
CPU families listed in FAMILIES get the option:

  ZenStates-Core (irusanov/ZenStates-Core, used by ZenTimings and several
  Linux Curve Optimizer tools), for desktop Ryzen:
    Hardware/Smu/Settings/Zen3Settings.cs   Mp1Smu.SMU_MSG_SetAllDldoPsmMargin = 0x36
    Hardware/Smu/Settings/Zen4Settings.cs   Mp1Smu.SMU_MSG_SetAllDldoPsmMargin = 0x36,
                                            Rsmu.SMU_MSG_GetDldoPsmMargin = 0xD5
    Hardware/Smu/Settings/Zen5Settings.cs   inherits Zen4Settings
    Hardware/Smu/Commands/SetPsmMarginAllCores.cs   arg0 = Utils.MakePsmMarginArg(margin),
                                            sent to MP1 when it has the command
    Utils.cs MakePsmMarginArg               ((margin < 0 ? 0x100000 : 0) + margin) & 0xffff
    Hardware/Smu/Commands/SetPsmMarginSingleCore.cs  "CO margin range from -30 to 30
                                            before Zen 4, and from -50 to 50 on Zen 4 and newer"
    Hardware/SMU.cs                         Dragon Range uses Zen4Settings (it reports as
                                            Raphael in ryzen_smu)
  RyzenAdj (FlyGoat/RyzenAdj), for mobile Ryzen:
    lib/api.c set_coall                     FAM_RENOIR, FAM_LUCIENNE, FAM_CEZANNE: MP1 0x55;
                                            FAM_VANGOGH: MP1 0x4C
    libryzenadj (Rust) set_coall            value = 0x100000 + offset, offset -30..30
  Also: ZenStates-Core APUSettings1.cs (Mp1Smu SetAllDldoPsmMargin = 0x55) and
  APUSettings1_Cezanne.cs (Rsmu GetDldoPsmMargin = 0xC3); Curve Optimizer on
  the Steam Deck (Van Gogh) confirmed in NGnius/PowerTools issue 84, and
  tested on a Steam Deck by the LinuxVitals author.

The ryzen_smu interface and CPU identification are in amd_smu.py.

Not supported, on purpose: Zen 2 and older (no Curve Optimizer), and the
families where reports say the SMU rejects it (Hawk Point, Strix) or that
are only listed in code without confirmation (Rembrandt, Phoenix).

Run as root (pkexec, and the Apply on Boot script):
    python3 -I amd_curve_optimizer.py --offset N [--igpu-offset N]
    python3 -I amd_curve_optimizer.py --read
It prints one line of JSON with the result. Detection (detect()) works as
any user. Standard library only.
"""

import argparse
import json
import os
import sys

try:
    from utils import amd_smu
except ImportError:   # run as a script (python -I), from the utils folder
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import amd_smu

SMU_DIR = amd_smu.SMU_DIR
SMU_STATUS = amd_smu.SMU_STATUS
SMU_OK = amd_smu.SMU_OK
RyzenSmu = amd_smu.RyzenSmu
SmuError = amd_smu.SmuError
driver_loaded = amd_smu.driver_loaded



def encode_zenstates(offset: int) -> int:
    """ZenStates-Core Utils.MakePsmMarginArg"""
    return ((0x100000 if offset < 0 else 0) + offset) & 0xffff


def encode_ryzenadj(offset: int) -> int:
    """libryzenadj set_coall: 0x100000 + offset"""
    return 0x100000 + offset


def decode_margin(raw: int) -> int:
    """Read-back margin: its low 16 bits, signed"""
    value = raw & 0xffff
    return value - 0x10000 if value >= 0x8000 else value


class Family:
    def __init__(self, name, kind, mailbox, command, encode, low, high, readback=None, source=""):
        self.name = name
        self.kind = kind            # 'desktop' (PBO Curve Optimizer) or 'mobile'
        self.mailbox = mailbox      # ryzen_smu command file: 'mp1_smu_cmd' or 'rsmu_cmd'
        self.command = command      # "set margin for all cores"
        self.encode = encode
        self.low, self.high = low, high
        self.readback = readback    # (mailbox, command) of "get margin of one core", if known
        self.source = source


# ryzen_smu codename index (amkillam/ryzen_smu smu.h, enum smu_processor_codename)
FAMILIES = {
    amd_smu.VERMEER: Family("Vermeer (Ryzen 5000 desktop)", 'desktop', 'mp1_smu_cmd', 0x36, encode_zenstates, -30, 30,
               source="ZenStates-Core Zen3Settings.cs"),
    amd_smu.RAPHAEL: Family("Raphael / Dragon Range (Ryzen 7000)", 'desktop', 'mp1_smu_cmd', 0x36, encode_zenstates, -50, 50,
               readback=('rsmu_cmd', 0xD5), source="ZenStates-Core Zen4Settings.cs"),
    amd_smu.GRANITERIDGE: Family("Granite Ridge / Fire Range (Ryzen 9000)", 'desktop', 'mp1_smu_cmd', 0x36, encode_zenstates, -50, 50,
               readback=('rsmu_cmd', 0xD5), source="ZenStates-Core Zen5Settings.cs (Zen4Settings)"),
    amd_smu.RENOIR: Family("Renoir (Ryzen 4000 mobile)", 'mobile', 'mp1_smu_cmd', 0x55, encode_ryzenadj, -30, 30,
              source="RyzenAdj set_coall FAM_RENOIR"),
    amd_smu.LUCIENNE: Family("Lucienne (Ryzen 5000 mobile)", 'mobile', 'mp1_smu_cmd', 0x55, encode_ryzenadj, -30, 30,
               source="RyzenAdj set_coall FAM_LUCIENNE"),
    amd_smu.CEZANNE: Family("Cezanne (Ryzen 5000 mobile / APU)", 'mobile', 'mp1_smu_cmd', 0x55, encode_ryzenadj, -30, 30,
               readback=('rsmu_cmd', 0xC3), source="RyzenAdj set_coall FAM_CEZANNE"),
    amd_smu.VANGOGH: Family("Van Gogh (Steam Deck)", 'mobile', 'mp1_smu_cmd', 0x4C, encode_ryzenadj, -30, 30,
               source="RyzenAdj set_coall FAM_VANGOGH"),
}

# iGPU curve offset ("cogfx" in RyzenAdj), all GPU cores. Only where the
# sources agree; tried in order until the SMU accepts one:
#   ZenStates-Core SetGpuPsmMargin.cs: RSMU, arg Utils.MakePsmMarginArg(margin);
#     APUSettings1.cs Rsmu SetGpuPsmMargin = 0x53 (Renoir, Lucienne, Cezanne),
#     APUSettings1_Cezanne.cs Rsmu GetGpuPsmMargin = 0xC6,
#     APUSettings1_Rembrandt.cs Rsmu SetGpuPsmMargin = 0xB7, GetGpuPsmMargin = 0x30
#   RyzenAdj set_cogfx: Renoir/Lucienne/Cezanne MP1 0x64; Rembrandt PSMU (RSMU) 0xB7;
#     libryzenadj: "the base of this value is 0x100000 and can go -/+ 30"
#   Phoenix and Hawk Point: the sources disagree (RyzenAdj PSMU 0xB7, last
#     changed 2023-12-11, commit dac383e; ZenStates-Core
#     APUSettings1_Phoenix.cs Rsmu SetGpuPsmMargin = 0x1F, GetGpuPsmMargin =
#     0x20, set 2026-05-05, commit ebf63eb, after ZenStates had ported
#     RyzenAdj's IDs in 2026-02). The newer one, ZenStates-Core, is used
#     (SMU.cs uses APUSettings1_Phoenix for Phoenix, Phoenix2 and HawkPoint).
# Left out: Van Gogh (RyzenAdj uses RSMU, which ryzen_smu doesn't have there;
# the SMU doesn't take it on a Steam Deck, tested by the LinuxVitals author),
# Strix Halo (RyzenAdj: "0xB7 is rejected on this architecture").
class IgpuFamily:
    def __init__(self, name, attempts, readback=None, low=-30, high=30):
        self.name = name
        self.attempts = attempts    # [(mailbox, command, encode)]
        self.readback = readback    # (mailbox, command), if known
        self.low, self.high = low, high


_RSMU, _MP1 = 'rsmu_cmd', 'mp1_smu_cmd'
_APU1_GFX = [(_RSMU, 0x53, encode_zenstates), (_MP1, 0x64, encode_ryzenadj)]
IGPU_FAMILIES = {
    amd_smu.RENOIR: IgpuFamily("Renoir", _APU1_GFX),
    amd_smu.LUCIENNE: IgpuFamily("Lucienne", _APU1_GFX),
    amd_smu.CEZANNE: IgpuFamily("Cezanne", _APU1_GFX, readback=(_RSMU, 0xC6)),
    amd_smu.REMBRANDT: IgpuFamily("Rembrandt", [(_RSMU, 0xB7, encode_zenstates)], readback=(_RSMU, 0x30)),
    amd_smu.PHOENIX: IgpuFamily("Phoenix", [(_RSMU, 0x1F, encode_zenstates)], readback=(_RSMU, 0x20)),
    amd_smu.HAWKPOINT: IgpuFamily("Hawk Point", [(_RSMU, 0x1F, encode_zenstates)], readback=(_RSMU, 0x20)),
}


def detect(cpuinfo='/proc/cpuinfo'):
    """The supported Family of this CPU, or None (works as any user)"""
    return FAMILIES.get(amd_smu.codename(cpuinfo))


def detect_igpu(cpuinfo='/proc/cpuinfo'):
    """The supported IgpuFamily of this CPU, or None (works as any user)"""
    return IGPU_FAMILIES.get(amd_smu.codename(cpuinfo))


def _prepare(table, smu, cpuinfo, what):
    """(codename, family, smu, error message)"""
    codename = amd_smu.codename(cpuinfo)
    family = table.get(codename)
    if family is None:
        return None, None, None, f"This CPU is not one of the families with a confirmed {what} command."
    smu = smu or RyzenSmu()
    if not amd_smu.load_driver(smu.dir):
        return codename, family, None, "The ryzen_smu driver is not loaded."
    problem = amd_smu.check_codename(smu, codename)   # the driver must agree about the CPU
    if problem:
        return codename, family, None, f"{problem} ({family.name})"
    return codename, family, smu, None


def _read_margin(smu, readback):
    if not readback or not smu.has_mailbox(readback[0]):
        return None
    try:
        status, words = smu.command(readback[0], readback[1], [0])   # core / mask 0
    except SmuError:
        return None
    return decode_margin(words[0]) if status == SMU_OK else None


def _apply(table, offset, smu, cpuinfo, what, attempts_of, readback_label):
    codename, family, smu_checked, error = _prepare(table, smu, cpuinfo, what)
    if family is None:
        return {'ok': False, 'message': error}
    if not family.low <= offset <= family.high:
        return {'ok': False, 'message': f"Offset {offset} is outside {family.low}..{family.high} "
                                        f"for {family.name}."}
    if error:
        return {'ok': False, 'message': error}
    smu = smu_checked

    status = None
    for mailbox, command, encode in attempts_of(family):
        if not smu.has_mailbox(mailbox):
            continue
        try:
            status, _ = smu.command(mailbox, command, [encode(offset)])
        except SmuError as e:
            return {'ok': False, 'message': str(e)}
        if status == SMU_OK:
            break
    if status is None:
        return {'ok': False, 'message': "No ryzen_smu mailbox for this command."}
    result = {'ok': status == SMU_OK, 'family': family.name, 'offset': offset,
              'status': amd_smu.status_text(status), 'readback': None}
    if status != SMU_OK:
        result['message'] = f"The SMU did not accept the command: {result['status']}."
        return result

    result['readback'] = _read_margin(smu, family.readback)
    if result['readback'] is None:
        result['message'] = "Accepted by the SMU."
    elif result['readback'] == offset:
        result['message'] = f"Accepted by the SMU; {readback_label} reads back {offset:+d}."
    else:
        result['ok'] = False
        result['message'] = (f"The SMU accepted the command, but {readback_label} reads back "
                             f"{result['readback']:+d} instead of {offset:+d}.")
    return result


def apply_offset(offset: int, smu: RyzenSmu = None, cpuinfo='/proc/cpuinfo') -> dict:
    """Set the all-core Curve Optimizer offset; returns a result dict"""
    return _apply(FAMILIES, offset, smu, cpuinfo, "Curve Optimizer",
                  lambda f: [(f.mailbox, f.command, f.encode)], "core 0")


def apply_igpu_offset(offset: int, smu: RyzenSmu = None, cpuinfo='/proc/cpuinfo') -> dict:
    """Set the iGPU curve offset; returns a result dict"""
    return _apply(IGPU_FAMILIES, offset, smu, cpuinfo, "iGPU curve offset",
                  lambda f: f.attempts, "the iGPU")


def read_offsets(smu: RyzenSmu = None, cpuinfo='/proc/cpuinfo') -> dict:
    """Current offsets, where the SMU can report them: {'cpu': n or None, 'igpu': n or None}"""
    values = {'cpu': None, 'igpu': None}
    for key, table in (('cpu', FAMILIES), ('igpu', IGPU_FAMILIES)):
        _codename, family, checked, error = _prepare(table, smu, cpuinfo, key)
        if not error:
            values[key] = _read_margin(checked, family.readback)
    return {'ok': True, 'values': values}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Set AMD Curve Optimizer offsets (root).")
    parser.add_argument('--offset', type=int, help="all-core CPU offset, in Curve Optimizer counts")
    parser.add_argument('--igpu-offset', type=int, help="iGPU offset, in Curve Optimizer counts")
    parser.add_argument('--read', action='store_true', help="print the offsets the SMU reports")
    args = parser.parse_args(argv)
    if args.read:
        print(json.dumps(read_offsets()))
        return 0
    if args.offset is None and args.igpu_offset is None:
        parser.error("nothing to set")
    results = []
    if args.offset is not None:
        results.append(apply_offset(args.offset))
    if args.igpu_offset is not None:
        r = apply_igpu_offset(args.igpu_offset)
        r['message'] = "iGPU: " + r['message']
        results.append(r)
    result = results[0] if len(results) == 1 else {
        'ok': all(r['ok'] for r in results), 'message': " ".join(r['message'] for r in results)}
    print(json.dumps(result))
    return 0 if result['ok'] else 1   # not 126/127: pkexec uses those itself


if __name__ == '__main__':
    sys.exit(main())
