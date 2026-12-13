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

"""Dark mode setting and theme change tracking.

GTK >= 4.20 has gtk-interface-color-scheme; older GTK4 versions only have
the (since deprecated) gtk-application-prefer-dark-theme.

Graphs look up their colors once and keep them until generation() changes,
instead of querying the style context on every redraw.
"""

import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk

COLOR_SCHEME_PROP = "gtk-interface-color-scheme"
LEGACY_DARK_PROP = "gtk-application-prefer-dark-theme"

_generation = 0


def _has_color_scheme(settings) -> bool:
    return settings.find_property(COLOR_SCHEME_PROP) is not None


def set_dark(settings, dark: bool) -> None:
    if _has_color_scheme(settings):
        scheme = Gtk.InterfaceColorScheme.DARK if dark else Gtk.InterfaceColorScheme.LIGHT
        settings.set_property(COLOR_SCHEME_PROP, scheme)
    else:
        settings.set_property(LEGACY_DARK_PROP, dark)


def is_dark(settings) -> bool:
    if _has_color_scheme(settings):
        return settings.get_property(COLOR_SCHEME_PROP) == Gtk.InterfaceColorScheme.DARK
    return bool(settings.get_property(LEGACY_DARK_PROP))


def generation() -> int:
    """Changes whenever the theme or color scheme changes."""
    return _generation


def _bump(*_args):
    global _generation
    _generation += 1


def watch_theme_changes(settings) -> None:
    for prop in (COLOR_SCHEME_PROP, LEGACY_DARK_PROP, "gtk-theme-name"):
        if settings.find_property(prop) is not None:
            settings.connect(f"notify::{prop}", _bump)


class CachedThemeColors:
    """Mixin for graph widgets: theme_colors() returns get_theme_colors(),
    recomputed only after a theme change."""

    _colors_generation = -1
    _colors_cache = None

    def theme_changed(self) -> bool:
        """True if the theme changed since the colors were last looked up"""
        return self._colors_generation != generation()

    def theme_colors(self):
        gen = generation()
        if self._colors_cache is None or self._colors_generation != gen:
            self._colors_cache = self.get_theme_colors()
            self._colors_generation = gen
        return self._colors_cache
