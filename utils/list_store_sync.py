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


def sync_list_store(store, rows, previous_rows, key_column=0):
    """Make a Gtk.ListStore show rows, touching as little as possible.

    previous_rows is what the last call wrote (None the first time). If
    nothing changed, the store is left alone; if the same items are listed
    in the same order, only the changed rows are updated, which keeps the
    selection and scroll position; otherwise the store is rebuilt.

    Returns the rows to pass as previous_rows next time.
    """
    rows = [list(r) for r in rows]
    if rows == previous_rows:
        return previous_rows
    columns = list(range(len(rows[0]))) if rows else []
    if (previous_rows is not None and len(rows) == len(previous_rows)
            and all(r[key_column] == p[key_column] for r, p in zip(rows, previous_rows))):
        tree_iter = store.get_iter_first()
        for row, old in zip(rows, previous_rows):
            if row != old:
                store.set(tree_iter, columns, row)
            tree_iter = store.iter_next(tree_iter)
    else:
        store.clear()
        for row in rows:
            store.append(row)
    return rows
