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


"""Icons for processes, for the Processes tab.

Each step is tried in turn; the first that finds an icon wins:

1. The application itself: installed applications and autostart entries
   (.desktop files) map a program, desktop id or window class to its icon.
   A process is known by its program name, its script (for Python, shell,
   ... programs) and the app or service its cgroup names (GNOME and KDE
   start apps in "app-<desktop id>-<n>.scope"; services run in
   "<name>.service").
2. An icon of the current theme named exactly like the program, its stem
   ("bluetoothd" -> "bluetooth") or its first word ("blueman-applet" ->
   "blueman"). Abbreviated desktop prefixes count as what they stand for
   ("gsd-..." is part of the GNOME settings daemon).
3. The program's package: the icon of the package's own applications
   (dpkg and pacman databases, see package_database.py).
4. A search where the installed applications vote: the candidates are the
   icons applications use whose name holds the program's name as whole
   words, and the icons of the applications that mention it in their name,
   generic name, keywords or command. The icon most applications use wins;
   one no application uses never does.
5. What the program does: the words of its package description or systemd
   unit description ("X color management daemon" -> "color"), as exact icon
   names and then through the same vote.
6. The desktop the program belongs to, named in its name, package or
   description ("xfce-polkit" -> the Xfce icon).

Results are cached per program. The package database is read by a
separate process; until it is done, steps 3 to 6 wait and the program is
looked up again then. Must be used from the GTK main thread.
"""

import json
import os
import re
import shlex
import shutil
import sys
from collections import Counter

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
from gi.repository import Gdk, Gio, GLib, Gtk

OWN_ICON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        'icon', 'LinuxVitals-Icon.png')

# Programs that run another program given as an argument
INTERPRETERS = re.compile(r'^(python[\d.]*|perl[\d.]*|ruby[\d.]*|node|nodejs|gjs|java|'
                          r'bash|sh|dash|zsh|fish|lua[\d.]*|php[\d.]*|mono|wine|wine64)$')
# Launchers in desktop files' Exec lines
LAUNCHERS = {'env', 'flatpak', 'snap', 'gtk-launch', 'dbus-launch', 'pkexec', 'sudo'}
# Too generic to search for
GENERIC = {'python', 'python3', 'bash', 'sh', 'init', 'systemd', 'kworker', 'sleep', 'cat',
           'grep', 'login', 'agetty', 'daemon', 'service', 'session', 'user', 'helper',
           'system', 'worker', 'kernel', 'proxy', 'applet', 'server', 'client', 'agent'}
# Words of descriptions that say nothing about what a program is for
DESCRIPTION_STOPWORDS = GENERIC | {
    'the', 'and', 'for', 'with', 'from', 'that', 'this', 'your', 'into', 'over', 'based',
    'manager', 'management', 'programs', 'program', 'tools', 'tool', 'utility', 'utilities',
    'library', 'libraries', 'simple', 'lightweight', 'small', 'modular', 'support', 'files',
    'file', 'data', 'interface', 'protocol', 'implementation', 'framework', 'common', 'core',
    'linux', 'unix', 'gnu', 'free', 'open', 'source', 'version', 'package', 'binaries',
    'runtime', 'module', 'modules', 'plugin', 'plugins', 'extension', 'extensions', 'policy',
    'scheduling', 'services', 'daemons', 'servers', 'clients', 'application', 'applications',
    'graphical', 'command', 'line', 'standard', 'generic', 'default', 'basic', 'main', 'other',
    'various', 'multi', 'general', 'purpose', 'realtime', 'agents', 'minimal', 'transitional',
    'dummy', 'shared', 'components', 'component', 'environment', 'desktop', 'background',
    'regular', 'processing', 'process', 'processes', 'access', 'manipulate', 'managing',
    'manage', 'start', 'stop', 'self', 'healing', 'metadata', 'interprocess', 'messaging',
    'message', 'messages', 'secure', 'remote', 'machine', 'machines', 'device', 'devices',
    'execute', 'commands', 'scheduled', 'running', 'handling', 'provides', 'using', 'users',
}
# Abbreviated prefixes that stand for a program family: tried as exact names
PREFIX_ICONS = {
    'gsd': ['gnome-settings', 'org.gnome.Settings', 'preferences-system'],
    'csd': ['cinnamon-settings', 'preferences-system'],
    'msd': ['mate-settings', 'preferences-system'],
}
# Desktops: a word that names one -> its icons, as the last fallback
DESKTOP_ICONS = {
    'xfce': ['xfce4-logo', 'org.xfce.xfdesktop', 'xfce'],
    'gnome': ['start-here-gnome', 'gnome-logo', 'org.gnome.Settings', 'gnome-settings'],
    'kde': ['kde', 'start-here-kde', 'plasma'],
    'plasma': ['plasma', 'kde', 'start-here-kde'],
    'mate': ['mate', 'start-here-mate'],
    'cinnamon': ['cinnamon', 'start-here-cinnamon'],
    'lxqt': ['lxqt', 'start-here-lxqt'],
    'lxde': ['lxde', 'start-here-lxde'],
}
DESKTOP_WORDS = {'xfce4': 'xfce', 'xfconf': 'xfce', 'libxfce4ui': 'xfce', 'kded5': 'kde',
                 'kded6': 'kde', 'kf5': 'kde', 'kf6': 'kde', **{d: d for d in DESKTOP_ICONS}}
MIN_SEARCH_LENGTH = 4   # shorter names only match an icon of exactly that name
MAX_WORDS = 4           # longest run of words indexed for the vote
UNIT_DIRS = ['/etc/systemd/system', '/run/systemd/system', '/usr/lib/systemd/system',
             '/lib/systemd/system', os.path.expanduser('~/.config/systemd/user'),
             '/etc/systemd/user', '/usr/lib/systemd/user']


def _words(name):
    return [w for w in re.split(r'[^a-z0-9]+', name.lower()) if w]


def _word_runs(words):
    """Every run of up to MAX_WORDS whole words, joined by '-'"""
    return {'-'.join(words[i:j]) for i in range(len(words))
            for j in range(i + 1, min(len(words), i + MAX_WORDS) + 1)}


def _desktop_dirs():
    """Folders of .desktop files: installed applications and autostart entries"""
    data_home = os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share')
    data_dirs = (os.environ.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share').split(':')
    config_home = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    config_dirs = (os.environ.get('XDG_CONFIG_DIRS') or '/etc/xdg').split(':')
    dirs = [os.path.join(d, 'applications') for d in
            [data_home] + data_dirs + ['/var/lib/flatpak/exports/share',
                                       os.path.expanduser('~/.local/share/flatpak/exports/share')]]
    dirs += ['/var/lib/snapd/desktop/applications']
    dirs += [os.path.join(d, 'autostart') for d in [config_home] + config_dirs]
    return [d for d in dict.fromkeys(dirs) if os.path.isdir(d)]


def _read_desktop_entry(path):
    """The [Desktop Entry] keys of a .desktop file"""
    entry, in_section = {}, False
    try:
        with open(path, errors='replace') as f:
            for line in f:
                line = line.strip()
                if line.startswith('['):
                    in_section = line == '[Desktop Entry]'
                elif in_section and '=' in line:
                    key, _, value = line.partition('=')
                    entry.setdefault(key.strip(), value.strip())
    except OSError:
        pass
    return entry


def _exec_program(exec_line):
    """The program a desktop file starts, past launchers and interpreters"""
    try:
        args = shlex.split(exec_line)
    except ValueError:
        args = exec_line.split()
    args = [a for a in args if not a.startswith('%')]
    while args:
        prog = os.path.basename(args[0])
        if prog in LAUNCHERS:
            args = args[1:]
            if prog == 'flatpak' and args[:1] == ['run']:
                args = [a for a in args[1:] if not a.startswith('-')][:1]
            while args and ('=' in args[0] or args[0].startswith('-')):
                args = args[1:]   # env VAR=x, launcher options
            continue
        if INTERPRETERS.match(prog):
            if len(args) > 2 and args[1] == '-c' and prog in ('sh', 'bash', 'dash', 'zsh'):
                return _exec_program(args[2].removeprefix('exec '))   # sh -c "prog args"
            script = [a for a in args[1:] if not a.startswith('-')]
            return os.path.basename(script[0]) if script else prog
        return prog
    return None


def _strip_name(name):
    """Comparable form of a program or app name"""
    name = name.lower()
    for suffix in ('.desktop', '.py', '.sh', '.pl', '.rb', '.js', '.bin', '.exe', '.appimage'):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    return name


PACKAGE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'package_database.py')


class Packages:
    """What utils/package_database.py found (see there)"""

    def __init__(self, data=None):
        data = data or {}
        self.package_of = data.get('package_of', {})
        self.desktops = data.get('desktops', {})
        self.description = data.get('description', {})

    def package_for(self, path):
        # /usr/bin/x and /bin/x are the same file on merged-/usr systems
        variants = [path, path[4:] if path.startswith('/usr/') else '/usr' + path]
        return next((self.package_of[v] for v in variants if v in self.package_of), None)


class AppIconResolver:
    def __init__(self):
        self.theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        self.generation = 0            # goes up when lookups should be redone
        self.theme.connect('changed', self._theme_changed)
        self._known = None             # name -> desktop file Icon value
        self._usage = Counter()        # Icon value -> number of applications using it
        self._vote_index = {}          # run of words -> icons it leads to
        self._desktop_icons = {}       # .desktop path -> its Icon value
        self._packages = None          # Packages, once read
        self._reading_packages = False
        self._unit_descriptions = {}
        self._lookups = {}             # (names, cgroup unit) -> icon key or None
        self._waiting = set()          # lookups waiting for the package database
        self._icons = {}               # icon key -> Gio.Icon (one object per key)
        self.own_pid = os.getpid()

    @property
    def ready(self):
        """False until the package database is read (lookups are partial)"""
        return self._packages is not None

    def _theme_changed(self, *_args):
        self.generation += 1
        self._lookups.clear()

    # --- installed applications and autostart entries ----------------------

    def _load_known(self):
        known, usage, desktop_icons = {}, Counter(), {}
        vote_index = {}
        def index(text, icon):
            for run in _word_runs(_words(text)):
                vote_index.setdefault(run, set()).add(icon)
        def add(name, icon):
            if name:
                known.setdefault(_strip_name(name), icon)
        for directory in _desktop_dirs():
            for root, _dirs, files in os.walk(directory):
                for file in files:
                    if not file.endswith('.desktop'):
                        continue
                    path = os.path.join(root, file)
                    entry = _read_desktop_entry(path)
                    icon = entry.get('Icon')
                    if not icon or entry.get('Type', 'Application') != 'Application':
                        continue
                    desktop_icons[path] = icon
                    desktop_id = file[:-len('.desktop')]
                    add(desktop_id, icon)
                    add(desktop_id.rsplit('.', 1)[-1], icon)   # org.gnome.Nautilus -> nautilus
                    add(entry.get('StartupWMClass'), icon)
                    add(_exec_program(entry.get('TryExec') or entry.get('Exec', '')), icon)
                    if entry.get('Exec'):
                        add(_exec_program(entry['Exec']), icon)
                    usage[icon] += 1
                    # the vote's candidates: the icon's own name, and what the
                    # application is called and starts
                    texts = [desktop_id, entry.get('Name', ''), entry.get('GenericName', ''),
                             _exec_program(entry.get('Exec', '')) or '']
                    texts += entry.get('Keywords', '').split(';')
                    if not os.path.isabs(icon):
                        texts.append(icon)
                    for text in texts:
                        index(text, icon)
        self._known, self._usage, self._vote_index = known, usage, vote_index
        self._desktop_icons = desktop_icons

    # --- package database -------------------------------------------------

    def _read_packages(self):
        """Read the package database in a separate process: it takes about a
        second, which in a thread would slow the whole interface down"""
        if self._reading_packages:
            return
        self._reading_packages = True

        def done(process, result):
            data = None
            try:
                _ok, stdout, _stderr = process.communicate_utf8_finish(result)
                data = json.loads(stdout or '{}')
            except (GLib.Error, ValueError):
                pass
            self._packages = Packages(data)
            self._waiting.clear()
            self._lookups.clear()
            self.generation += 1     # processes are looked up again

        try:
            process = Gio.Subprocess.new([sys.executable, '-I', PACKAGE_SCRIPT],
                                         Gio.SubprocessFlags.STDOUT_PIPE
                                         | Gio.SubprocessFlags.STDERR_SILENCE)
            process.communicate_utf8_async(None, None, done)
        except GLib.Error:
            self._packages = Packages()

    # --- searching ----------------------------------------------------------

    def _usable(self, icon):
        return os.path.isfile(icon) if os.path.isabs(icon) else self.theme.has_icon(icon)

    def _exact(self, names):
        for name in names:
            if name and self.theme.has_icon(name):
                return name
        return None

    def _vote(self, term):
        """The icon most applications use among the search results for a
        term, or None (see the module description)"""
        term_words = _words(term)
        if not term_words:
            return None
        candidates = self._vote_index.get('-'.join(term_words), ())
        ranked = sorted((icon for icon in candidates if self._usage[icon] > 0 and self._usable(icon)),
                        key=lambda icon: (-self._usage[icon],
                                          not _words(icon)[:len(term_words)] == term_words,
                                          icon.endswith('-symbolic'), len(icon), icon))
        return ranked[0] if ranked else None

    def _search(self, terms, word_by_word=False):
        """Exact icon names, then the vote. For a program's names all exact
        names come first; description words are taken one at a time, so an
        early word wins over a later one."""
        terms = [t for t in dict.fromkeys(terms) if len(t) >= MIN_SEARCH_LENGTH and t not in GENERIC]
        if word_by_word:
            return next(filter(None, (self._exact([t]) or self._vote(t) for t in terms)), None)
        return self._exact(terms) or next(filter(None, map(self._vote, terms)), None)

    def _package_icon(self, package):
        """The icon the package's own applications use most"""
        icons = Counter(self._desktop_icons[p] for p in self._packages.desktops.get(package, [])
                        if p in self._desktop_icons)
        for icon, _count in icons.most_common():
            if self._usable(icon):
                return icon
        return None

    def _unit_description(self, unit):
        if unit not in self._unit_descriptions:
            description = ''
            for folder in UNIT_DIRS:
                try:
                    with open(os.path.join(folder, unit), errors='replace') as f:
                        for line in f:
                            if line.startswith('Description='):
                                description = line[12:].strip()
                                break
                    break
                except OSError:
                    continue
            self._unit_descriptions[unit] = description
        return self._unit_descriptions[unit]

    # --- per process -------------------------------------------------------

    @staticmethod
    def _cgroup_unit(pid):
        try:
            with open(f'/proc/{pid}/cgroup') as f:
                return f.read().strip().rsplit('/', 1)[-1]
        except OSError:
            return ''

    @staticmethod
    def _unit_names(unit):
        """App or service names from a cgroup unit"""
        match = re.match(r'app-(?:flatpak-|gnome-|kde-|snap\.)?(.+?)(?:-\d+)?\.scope$', unit) \
            or re.match(r'app-(?:flatpak-|gnome-|kde-)?(.+?)(?:@[^.]*)?\.(?:service|slice)$', unit) \
            or re.match(r'(.+?)(?:@[^.]*)?\.service$', unit)
        if not match:
            return []
        name = match.group(1).replace('\\x2d', '-')
        names = [name]
        if '.' in name:
            names.append(name.rsplit('.', 1)[-1])   # org.mozilla.firefox -> firefox
        return names

    @staticmethod
    def _program_path(pid, args):
        try:
            path = os.readlink(f'/proc/{pid}/exe').removesuffix(' (deleted)')
            if not INTERPRETERS.match(os.path.basename(path)):
                return path
        except OSError:
            pass   # another user's process
        program = args[0]
        if INTERPRETERS.match(os.path.basename(program)):
            script = [a for a in args[1:] if not a.startswith('-')]
            program = script[0] if script else program
        if not os.path.isabs(program):
            program = shutil.which(program) or program
        return os.path.realpath(program) if os.path.isabs(program) else None

    def icon_key(self, pid, comm, name, args, ppid):
        """Icon for a process: 'file:<path>', 'theme:<name>', or None"""
        if pid == self.own_pid:
            return 'file:' + OWN_ICON
        if pid == 2 or ppid == 2 or not args:
            return None    # kernel threads
        unit = self._cgroup_unit(pid)
        names = [name, comm, os.path.basename(args[0])]
        if INTERPRETERS.match(os.path.basename(args[0])) or INTERPRETERS.match(comm):
            script = [a for a in args[1:] if not a.startswith('-')]
            if script:
                names.insert(0, os.path.basename(script[0]))
        names += self._unit_names(unit)
        names = [n for n in dict.fromkeys(_strip_name(n) for n in names if n)
                 if not INTERPRETERS.match(n)]
        lookup = (tuple(names), unit)
        if lookup in self._lookups:
            return self._lookups[lookup]
        if lookup in self._waiting:
            return None          # needs the package database, still being read

        found, final = self._find(names, lambda: self._program_path(pid, args), unit)
        key = None
        if found:
            key = ('file:' + found) if os.path.isabs(found) else ('theme:' + found)
        if final:
            self._lookups[lookup] = key
        else:
            self._waiting.add(lookup)
        return key

    def _find(self, names, program_path, unit):
        """(icon or None, final); program_path() gives the program's file"""
        if self._known is None:
            self._load_known()
            self._read_packages()

        # 1. the application itself
        for n in names:
            if self._known.get(n):
                return self._known[n], True

        # 2. exact icon names: the program, its stem, its first word
        stems, first_words, family = [], [], []
        for n in names:
            stems.append(n)
            stem = re.sub(r'(-?daemon|-?service|-?server|-?helper|-?agent|-?applet|d)$', '', n)
            stem = re.sub(r'[-_.]?\d+(\.\d+)*$', '', stem)
            if stem and stem != n and stem not in GENERIC:
                stems.append(stem)
            words = _words(n)
            if words and words[0] in PREFIX_ICONS:
                family += PREFIX_ICONS[words[0]]
            elif len(words) > 1 and len(words[0]) >= MIN_SEARCH_LENGTH and words[0] not in GENERIC:
                first_words.append(words[0])      # blueman-applet -> blueman
        found = self._exact(stems + first_words + family)
        if found:
            return found, True

        if self._packages is None:
            return None, False            # steps 3 to 6 once the packages are read

        # 3. the package's own applications
        program = program_path()
        package = self._packages.package_for(program) if program else None
        if package:
            found = self._package_icon(package)
            if found:
                return found, True

        # 4. the installed applications vote on the program's names
        found = self._search(stems)
        if found:
            return found, True

        # 5. what the program does
        descriptions = [self._packages.description.get(package, '') if package else '']
        if unit.endswith('.service'):
            descriptions.insert(0, self._unit_description(unit))
        for description in descriptions:
            found = self._search([w for w in _words(description)
                                  if w not in DESCRIPTION_STOPWORDS and w not in DESKTOP_WORDS],
                                 word_by_word=True)
            if found:
                return found, True

        # 6. the desktop it belongs to
        evidence = [w for n in names for w in _words(n)] + _words(package or '')
        evidence += [w for d in descriptions for w in _words(d)]
        for word in evidence:
            desktop = DESKTOP_WORDS.get(word)
            if desktop:
                found = self._exact(DESKTOP_ICONS[desktop])
                if found:
                    return found, True
        return None, True

    def icon(self, key):
        """The Gio.Icon of a key (the same object every time), or None"""
        if not key:
            return None
        icon = self._icons.get(key)
        if icon is None:
            kind, _, value = key.partition(':')
            icon = (Gio.FileIcon.new(Gio.File.new_for_path(value)) if kind == 'file'
                    else Gio.ThemedIcon.new(value))
            self._icons[key] = icon
        return icon
