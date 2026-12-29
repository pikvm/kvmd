# SPDX-License-Identifier: GPL-3.0-or-later

import unicodedata
from pathlib import Path

from kvmd.keyboard.korean import korean_runs


def test_runs() -> None:
    assert list(korean_runs("")) == []
    assert list(korean_runs("PiKVM 한글! 123")) == [(False, "PiKVM "), (True, "gksrmf"), (False, "! 123")]
    assert list(korean_runs("안녕하세요")) == [(True, "dkssudgktpdy")]
    assert list(korean_runs("값꽉왜읽힣")) == [(True, "rkqtRhkrdhodlfrglg")]
    assert list(korean_runs("ㄲㅙㄳㅢㅖ")) == [(True, "RhortmlP")]
    assert list(korean_runs("한글")) == [(True, "gksrmf")]
    assert list(korean_runs("ABC\t123\n")) == [(False, "ABC\t123\n")]


def test_syllables() -> None:
    # Cross-check Unicode decomposition with an independent jamo lookup.
    jamo = dict(zip("ᄀᄁᄂᄃᄄᄅᄆᄇᄈᄉᄊᄋᄌᄍᄎᄏᄐᄑᄒ", "rRseEfaqQtTdwWczxvg"))
    jamo.update(zip("ᅡᅢᅣᅤᅥᅦᅧᅨᅩᅪᅫᅬᅭᅮᅯᅰᅱᅲᅳᅴᅵ", "k o i O j p u P h hk ho hl y n nj np nl b m ml l".split()))
    jamo.update(zip("ᆨᆩᆪᆫᆬᆭᆮᆯᆰᆱᆲᆳᆴᆵᆶᆷᆸᆹᆺᆻᆼᆽᆾᆿᇀᇁᇂ", "r R rt s sw sg e f fr fa fq ft fx fv fg a q qt t T d w c z x v g".split()))
    for code in range(0xAC00, 0xD7A4):
        ch = chr(code)
        expected = "".join(jamo[c] for c in unicodedata.normalize("NFD", ch))
        assert list(korean_runs(ch)) == [(True, expected)]


def test_ime_events() -> None:
    from evdev import ecodes
    from kvmd.keyboard.keysym import build_symmap
    from kvmd.keyboard.printer import korean_to_evdev_keys, text_to_evdev_keys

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
