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

from pathlib import Path

from evdev import ecodes

from kvmd.keyboard.korean import _INITIAL
from kvmd.keyboard.korean import _MEDIAL
from kvmd.keyboard.korean import _FINAL
from kvmd.keyboard.korean import korean_runs
from kvmd.keyboard.keysym import build_symmap
from kvmd.keyboard.printer import korean_to_evdev_keys
from kvmd.keyboard.printer import text_to_evdev_keys


# =====
def test_runs() -> None:
    assert not list(korean_runs(""))
    assert list(korean_runs("PiKVM 한글! 123")) == [(False, "PiKVM "), (True, "gksrmf"), (False, "! 123")]
    assert list(korean_runs("안녕하세요")) == [(True, "dkssudgktpdy")]
    assert list(korean_runs("값꽉왜읽힣")) == [(True, "rkqtRhkrdhodlfrglg")]
    assert list(korean_runs("ㄲㅙㄳㅢㅖ")) == [(True, "RhortmlP")]
    assert list(korean_runs("한글")) == [(True, "gksrmf")]
    assert list(korean_runs("ABC\t123\n")) == [(False, "ABC\t123\n")]


def test_syllables() -> None:
    # NFD omits the trailing jamo when a syllable has no final consonant.
    jamo = dict(zip("ᄀᄁᄂᄃᄄᄅᄆᄇᄈᄉᄊᄋᄌᄍᄎᄏᄐᄑᄒ", _INITIAL, strict=True))
    jamo.update(zip("ᅡᅢᅣᅤᅥᅦᅧᅨᅩᅪᅫᅬᅭᅮᅯᅰᅱᅲᅳᅴᅵ", _MEDIAL, strict=True))
    jamo.update(zip("ᆨᆩᆪᆫᆬᆭᆮᆯᆰᆱᆲᆳᆴᆵᆶᆷᆸᆹᆺᆻᆼᆽᆾᆿᇀᇁᇂ", _FINAL[1:], strict=True))
    for code in range(0xAC00, 0xD7A4):
        ch = chr(code)
        expected = "".join(jamo[c] for c in unicodedata.normalize("NFD", ch))
        assert list(korean_runs(ch)) == [(True, expected)]


def test_ime_events() -> None:
    symmap = build_symmap(str(Path(__file__).resolve().parents[3] / "contrib/keymaps/ko-kr"))
    toggle = [(ecodes.KEY_RIGHTALT, True), (ecodes.KEY_RIGHTALT, False)]
    events = list(korean_to_evdev_keys("A까B", symmap))
    assert events == [
        *text_to_evdev_keys("A", symmap), *toggle,
        (ecodes.KEY_LEFTSHIFT, True), (ecodes.KEY_R, True), (ecodes.KEY_R, False),
        (ecodes.KEY_LEFTSHIFT, False), (ecodes.KEY_K, True), (ecodes.KEY_K, False),
        *toggle, *text_to_evdev_keys("B", symmap),
    ]
    assert list(korean_to_evdev_keys("abc", symmap)) == list(text_to_evdev_keys("abc", symmap))
