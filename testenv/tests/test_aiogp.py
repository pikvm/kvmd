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


import asyncio
import contextlib
import time

from types import SimpleNamespace
from typing import AsyncGenerator
from typing import Callable
from typing import Any

import pytest

from kvmd import aiogp
from kvmd import aiotools


# =====
@contextlib.asynccontextmanager
async def _make_value(  # pylint: disable=protected-access
    on_change: (Callable[[], None] | None),
    notifier: (aiotools.AioNotifier | None)=None,
) -> AsyncGenerator[aiogp._DebouncedValue]:

    before = asyncio.all_tasks()
    value = aiogp._DebouncedValue(  # pylint: disable=protected-access
        initial=False,
        debounce=0,
        notifier=(notifier or aiotools.AioNotifier()),
        loop=asyncio.get_running_loop(),
        on_change=on_change,
    )
    try:
        yield value
    finally:
        # The debounce consumer runs forever, stop it like the event loop does on exit
        await asyncio.sleep(0)
        consumers = asyncio.all_tasks() - before
        for consumer in consumers:
            consumer.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        assert len(consumers) == 1
        assert not (asyncio.all_tasks() - before)


async def _set(value: aiogp._DebouncedValue, state: bool) -> None:  # pylint: disable=protected-access
    value.set(state)
    await asyncio.sleep(0.01)


# =====
@pytest.mark.asyncio
async def test_ok__on_change() -> None:
    seen: list[bool] = []
    async with _make_value(lambda: seen.append(value.get())) as value:
        for state in [False, True, True, False, False, True]:
            await _set(value, state)
        # Only the real changes, and the new value is already readable
        assert seen == [True, False, True]


@pytest.mark.asyncio
async def test_ok__without_on_change() -> None:
    async with _make_value(None) as value:
        await _set(value, True)
        assert value.get()


@pytest.mark.asyncio
async def test_fail__on_change() -> None:
    calls: list[bool] = []

    def on_change() -> None:
        calls.append(value.get())
        raise RuntimeError("Test failure")

    notifier = aiotools.AioNotifier()
    async with _make_value(on_change, notifier) as value:
        for state in [True, False, True]:
            await _set(value, state)
            # The debounce consumer is still alive, keeps the value updated and notifies about it
            assert value.get() == state
            assert (await notifier.wait(timeout=1)) == 0
        assert calls == [True, False, True]


# =====
class _FakeLineRequest:
    def __enter__(self) -> "_FakeLineRequest":
        return self

    def __exit__(self, *_: Any) -> None:
        pass

    def wait_edge_events(self, timeout: float) -> bool:
        _ = timeout
        time.sleep(0.01)
        return False

    def get_values(self, pins: list[int]) -> list[SimpleNamespace]:
        return [SimpleNamespace(value=0) for _ in pins]


@pytest.mark.asyncio
async def test_ok__reader__on_change(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict] = []

    class FakeValue:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)

        def set(self, value: bool) -> None:
            _ = value

    def on_change() -> None:
        pass

    monkeypatch.setattr(aiogp.gpiod, "request_lines", (lambda *_, **__: _FakeLineRequest()))
    monkeypatch.setattr(aiogp, "_DebouncedValue", FakeValue)
    reader = aiogp.AioReader(
        path="/dev/null",
        consumer="test",
        pins={
            5: aiogp.AioReaderPinParams(True, 0),
            3: aiogp.AioReaderPinParams(False, 0, on_change),
        },
        notifier=aiotools.AioNotifier(),
    )
    task = asyncio.create_task(reader.poll())
    try:
        async def wait() -> None:
            while len(created) < 2:
                await asyncio.sleep(0.001)

        await asyncio.wait_for(wait(), timeout=1)
        # The hook goes only to its own pin (the pins are sorted)
        assert [kwargs["on_change"] for kwargs in created] == [on_change, None]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
