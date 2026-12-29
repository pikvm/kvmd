# ========================================================================== #
#                                                                            #
#    KVMD - The main PiKVM daemon.                                           #
#                                                                            #
#    Copyright (C) 2026       sky-ranch                                      #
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


import unicodedata

from typing import Iterator


# =====
# Select ko-kr in the Text menu and start with the remote Windows Korean IME
# in English mode (A). The Type 1 layout uses Right Alt to toggle Hangul
# and Right Ctrl for Hanja. PiKVM cannot read the host's IME state.
#
# For /hid/print, the printer taps Right Alt before and after each Hangul
# run. This lets the IME compose Korean syllables while Latin text uses
# the usual US QWERTY keys. If a paste is interrupted, check the IME mode
# before trying again. The IME may combine adjacent standalone jamo.
#
# Modern Hangul in Unicode order. Uppercase letters require Shift.
_INITIAL = "rRseEfaqQtTdwWczxvg"
_MEDIAL = "k o i O j p u P h hk ho hl y n nj np nl b m ml l".split()
_FINAL = [""] + "r R rt s sw sg e f fr fa fq ft fx fv fg a q qt t T d w c z x v g".split()
_COMPAT = "r R rt s sw sg e E f fr fa fq ft fx fv fg a q Q qt t T d w W c z x v g".split() + _MEDIAL


def _dubeolsik(ch: str) -> str:
    # Unicode orders syllables from U+AC00 by initial (19), medial (21),
    # then final (28, including no final at index 0). Divide the offset
    # by 28 and then 21 to recover the three Dubeolsik table indices.
    # For example, 한 maps to ㅎ + ㅏ + ㄴ, typed as g + k + s.
    code = ord(ch)
    if 0xAC00 <= code <= 0xD7A3:
        (stem, final) = divmod(code - 0xAC00, 28)
        (initial, medial) = divmod(stem, 21)
        return _INITIAL[initial] + _MEDIAL[medial] + _FINAL[final]
    # Standalone compatibility jamo and conjoining jamo have separate
    # ranges. The first trailing consonant maps to index 1 in _FINAL.
    if 0x3131 <= code <= 0x3163:
        return _COMPAT[code - 0x3131]
    if 0x1100 <= code <= 0x1112:
        return _INITIAL[code - 0x1100]
    if 0x1161 <= code <= 0x1175:
        return _MEDIAL[code - 0x1161]
    if 0x11A8 <= code <= 0x11C2:
        return _FINAL[code - 0x11A7]
    return ""


def korean_runs(text: str) -> Iterator[tuple[bool, str]]:
    # Each run is printed separately so Shift is released before toggling the IME.
    hangul = False
    buf: list[str] = []
    for ch in unicodedata.normalize("NFC", text):
        keys = _dubeolsik(ch)
        if bool(keys) != hangul:
            if buf:
                yield (hangul, "".join(buf))
                buf.clear()
            hangul = bool(keys)
        buf.append(keys or ch)
    if buf:
        yield (hangul, "".join(buf))
