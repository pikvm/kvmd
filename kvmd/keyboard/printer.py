# ========================================================================== #
#                                                                            #
#    KVMD - The main PiKVM daemon.                                           #
#                                                                            #
#    Copyright (C) 2018-2024  Maxim Devaev <mdevaev@gmail.com>               #
#                                                                            #
#    This program is free software: you can redistribute it and/or modify    #
#    it under the terms of the GNU General Public License as published by    #
#    the Free Software Foundation, either version 3 of the License, or       #
#    (at your option) any later version.                                     #
#                                                                            #
#    This program is distributed in the hope that it will be useful,         #
#    but WITHOUT ANY WARRANTY; without even the implied warranty of          #
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the           #
#    GNU General Public License for more details.                            #
#                                                                            #
#    You should have received a copy of the GNU General Public License       #
#    along with this program.  If not, see <https://www.gnu.org/licenses/>.  #
#                                                                            #
# ========================================================================== #


import ctypes
import ctypes.util

from typing import Generator

from evdev import ecodes

from .keysym import SymmapModifiers
from .korean import korean_runs


# =====
def _load_libxkbcommon() -> ctypes.CDLL:
    path = ctypes.util.find_library("xkbcommon")
    if not path:
        raise RuntimeError("Where is libxkbcommon?")
    assert path
    lib = ctypes.CDLL(path)
    for (name, restype, argtypes) in [
        ("xkb_utf32_to_keysym", ctypes.c_uint32, [ctypes.c_uint32]),
    ]:
        func = getattr(lib, name)
        if not func:
            raise RuntimeError(f"Where is libc.{name}?")
        setattr(func, "restype", restype)
        setattr(func, "argtypes", argtypes)
    return lib


_libxkbcommon = _load_libxkbcommon()


def _ch_to_keysym(ch: str) -> int:
    assert len(ch) == 1
    return _libxkbcommon.xkb_utf32_to_keysym(ord(ch))


# =====
def text_to_evdev_keys(  # pylint: disable=too-many-branches
    text: str,
    symmap: dict[int, dict[int, int]],
) -> Generator[tuple[int, bool]]:

    shift = False
    altgr = False

    for ch in text:
        # https://stackoverflow.com/questions/12343987/convert-ascii-character-to-x11-keycode
        # https://www.ascii-code.com
        if ch == "\n":
            keys = {0: ecodes.KEY_ENTER}
        elif ch == "\t":
            keys = {0: ecodes.KEY_TAB}
        elif ch == " ":
            keys = {0: ecodes.KEY_SPACE}
        else:
            if ch in ["‚", "‘", "’"]:
                ch = "'"
            elif ch in ["„", "“", "”"]:
                ch = "\""
            elif ch == "–":  # Short
                ch = "-"
            elif ch == "—":  # Long
                ch = "--"
            if not ch.isprintable():
                continue
            try:
                keys = symmap[_ch_to_keysym(ch)]
            except Exception:
                continue

        for (mods, key) in keys.items():
            if mods & SymmapModifiers.CTRL:
                # Not supported yet
                continue

            need_shift = bool(mods & SymmapModifiers.SHIFT)
            need_altgr = bool(mods & SymmapModifiers.ALTGR)

            # Release the modifiers that are no longer needed BEFORE pressing
            # the new ones. Otherwise, switching between keys with different
            # modifiers (e.g. AltGr+key followed by Shift+key) briefly holds
            # both Shift and AltGr at the same time, which produces a wrong
            # symbol on many layouts and breaks the input.
            # See https://github.com/pikvm/pikvm/issues/1549
            if shift and not need_shift:
                yield (ecodes.KEY_LEFTSHIFT, False)
                shift = False
            if altgr and not need_altgr:
                yield (ecodes.KEY_RIGHTALT, False)
                altgr = False

            if need_shift and not shift:
                yield (ecodes.KEY_LEFTSHIFT, True)
                shift = True
            if need_altgr and not altgr:
                yield (ecodes.KEY_RIGHTALT, True)
                altgr = True

            yield (key, True)
            yield (key, False)
            break

    if shift:
        yield (ecodes.KEY_LEFTSHIFT, False)
    if altgr:
        yield (ecodes.KEY_RIGHTALT, False)


def korean_to_evdev_keys(
    text: str,
    symmap: dict[int, dict[int, int]],
) -> Generator[tuple[int, bool]]:

    # Windows Korean 101-key Type 1. Start and finish in Latin mode.
    for (hangul, keys) in korean_runs(text):
        if hangul:
            yield (ecodes.KEY_RIGHTALT, True)
            yield (ecodes.KEY_RIGHTALT, False)
        yield from text_to_evdev_keys(keys, symmap)
        if hangul:
            yield (ecodes.KEY_RIGHTALT, True)
            yield (ecodes.KEY_RIGHTALT, False)
