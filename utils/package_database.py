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


"""The installed packages' knowledge about programs, for process icons
(utils/app_icons.py): which package a program file belongs to, the
package's .desktop files, and its one-line description. Reads the dpkg
(Debian, Ubuntu, ...) or pacman (Arch, ...) database files.

Run as its own process, because reading the database takes about a second:
    python3 -I package_database.py
prints {"package_of": {path: package}, "desktops": {package: [paths]},
"description": {package: text}} as JSON. Only program files (executable)
and .desktop files are listed. Standard library only.
"""

import glob
import json
import os
class PackageDatabase:
    """Which package a program file belongs to, the package's .desktop files
    and its one-line description (dpkg or pacman)."""

    PROGRAM_DIRS = ('/usr/bin/', '/usr/sbin/', '/usr/libexec/', '/usr/lib/', '/bin/', '/sbin/',
                    '/usr/games/', '/opt/')

    def __init__(self):
        self.package_of = {}      # program or .desktop path -> package
        self.desktops = {}        # package -> [.desktop paths]
        self.description = {}     # package -> one-line description
        try:
            if os.path.isdir('/var/lib/dpkg/info'):
                self._read_dpkg()
            elif os.path.isdir('/var/lib/pacman/local'):
                self._read_pacman()
        except OSError:
            pass

    def _add_file(self, path, package):
        if path.endswith('.desktop'):
            self.package_of[path] = package
            self.desktops.setdefault(package, []).append(path)
        elif path.startswith(self.PROGRAM_DIRS):
            self.package_of[path] = package

    def _read_dpkg(self):
        for list_file in glob.glob('/var/lib/dpkg/info/*.list'):
            package = os.path.basename(list_file)[:-5].split(':')[0]
            try:
                with open(list_file, errors='replace') as f:
                    for line in f:
                        self._add_file(line.rstrip('\n'), package)
            except OSError:
                continue
        package = None
        with open('/var/lib/dpkg/status', errors='replace') as f:
            for line in f:
                if line.startswith('Package: '):
                    package = line[9:].strip()
                elif line.startswith('Description: ') and package:
                    self.description.setdefault(package, line[13:].strip())

    def _read_pacman(self):
        for folder in glob.glob('/var/lib/pacman/local/*/'):
            package = None
            try:
                with open(os.path.join(folder, 'desc'), errors='replace') as f:
                    lines = f.read().split('\n')
                for i, line in enumerate(lines[:-1]):
                    if line == '%NAME%':
                        package = lines[i + 1].strip()
                    elif line == '%DESC%' and package:
                        self.description[package] = lines[i + 1].strip()
                if not package:
                    continue
                with open(os.path.join(folder, 'files'), errors='replace') as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith('%'):
                            self._add_file('/' + line, package)
            except OSError:
                continue

    def as_json(self):
        programs = {path: package for path, package in self.package_of.items()
                    if path.endswith('.desktop')
                    or (os.path.isfile(path) and os.access(path, os.X_OK)
                        and '.so' not in os.path.basename(path))}
        return json.dumps({'package_of': programs, 'desktops': self.desktops,
                           'description': self.description})


if __name__ == '__main__':
    print(PackageDatabase().as_json())
