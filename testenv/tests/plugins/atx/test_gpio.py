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

from typing import AsyncGenerator
from typing import Callable
from typing import Any

import pytest

from kvmd import aiogp
from kvmd import aiotools
from kvmd.plugins.atx import gpio
from kvmd.plugins.atx.disabled import Plugin as DisabledPlugin
from kvmd.yamlconf import make_config


# =====
_MS = 1_000_000
_SEC = 1_000_000_000


def _make_blink(times: list[int]) -> gpio._PowerBlink:  # pylint: disable=protected-access
    blink: (gpio._PowerBlink | None) = None  # pylint: disable=protected-access
    for ts in times:
        blink = gpio._PowerBlink.make(blink, ts)  # pylint: disable=protected-access
    assert blink is not None
    return blink


@pytest.mark.parametrize("times_ms, power_blink, power_blink_regular", [
    ([0], False, False),
    ([0, 300], False, False),  # A single pulse
    ([0, 500, 1000], True, False),
    ([0, 500, 1000, 1500], True, False),
    ([0, 500, 1000, 1500, 2000], True, True),
    ([0, 200, 2000, 2200, 4000], True, True),  # Asymmetric ON and OFF phases
    ([0, 500, 1000, 1500, 2000, 2500, 3100], True, True),  # The difference is exactly 100 ms
    ([0, 500, 1000, 1500, 2000, 2500, 3400], True, False),  # A single 900 ms phase
    ([0, 500, 1000, 1500, 2000, 2500, 3400, 3900, 4400, 4900], True, False),
    ([0, 500, 1000, 1500, 2000, 2500, 3400, 3900, 4400, 4900, 5400], True, True),  # The 900 ms phase has gone
    ([0, 200, 2000, 2200, 4000, 5000], True, False),  # The same period, another duty cycle
    ([0, 2000, 4000, 7000, 9000], True, False),  # 2 and 3 seconds
    ([0, 4000, 8000, 12000], False, False),  # Each phase is longer than 3 seconds
    ([0, 500, 1000, 1500, 5000, 5500], False, False),  # Restarted after a long phase
    ([0, 500, 1000, 1500, 5000, 5500, 6000], True, False),
    ([0, 500, 1000, 1000], False, False),  # A zero-length phase restarts
])
def test_ok__power_blink__flags(times_ms: list[int], power_blink: bool, power_blink_regular: bool) -> None:
    blink = _make_blink([ts * _MS for ts in times_ms])
    assert blink.blink == power_blink
    assert blink.regular == power_blink_regular
    assert blink.deadline == times_ms[-1] * _MS + 3 * _SEC


@pytest.mark.parametrize("phase, power_blink", [
    (3 * _SEC - 1, True),
    (3 * _SEC, True),
    (3 * _SEC + 1, False),
])
def test_ok__power_blink__max_phase(phase: int, power_blink: bool) -> None:
    assert _make_blink([0, 500 * _MS, 500 * _MS + phase]).blink == power_blink


@pytest.mark.parametrize("diff, power_blink_regular", [
    (100 * _MS - 1, True),
    (100 * _MS, True),
    (100 * _MS + 1, False),
])
def test_ok__power_blink__tolerance(diff: int, power_blink_regular: bool) -> None:
    times = [0, 500 * _MS, 1000 * _MS, 1500 * _MS]
    times.append(times[-1] + 500 * _MS + diff)
    assert _make_blink(times).regular == power_blink_regular


# =====
class _FakeReader:
    # Like AioReader but without the GPIO thread: the real debounced values are set by the test
    def __init__(self, **kwargs: Any) -> None:
        self.pins: dict[int, aiogp.AioReaderPinParams] = kwargs["pins"]
        self.notifier: aiotools.AioNotifier = kwargs["notifier"]
        self.__values = {
            pin: aiogp._DebouncedValue(  # pylint: disable=protected-access
                initial=False,
                debounce=params.debounce,
                notifier=self.notifier,
                loop=asyncio.get_running_loop(),
                on_change=params.on_change,
            )
            for (pin, params) in self.pins.items()
        }

    def get(self, pin: int) -> bool:
        return (self.__values[pin].get() ^ self.pins[pin].inverted)

    def set(self, pin: int, state: bool) -> None:
        self.__values[pin].set(state ^ self.pins[pin].inverted)


class _FakeTime:
    def __init__(self) -> None:
        self.now = 0
        self.fail = False

    def monotonic_ns(self) -> int:
        if self.fail:
            raise RuntimeError("Test clock failure")
        return self.now


class _Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.time = _FakeTime()
        self.timers: list[float] = []  # The delays of the expiration wake-ups, they are fired by the test
        self.fail_timer = False
        self.states: list[tuple[bool, bool, bool, bool]] = []

        self.__readers: list[_FakeReader] = []
        self.__wakeups: list[tuple[Callable, tuple]] = []

        def make_reader(**kwargs: Any) -> _FakeReader:
            self.__readers.append(_FakeReader(**kwargs))
            return self.__readers[-1]

        loop = asyncio.get_running_loop()
        call_later = loop.call_later

        def capture_call_later(delay: float, callback: Callable, *args: Any, **kwargs: Any) -> Any:
            if self.__readers and callback == self.reader.notifier.notify:
                if self.fail_timer:
                    raise RuntimeError("Test timer failure")
                self.timers.append(delay)
                self.__wakeups.append((callback, args))
                return None
            return call_later(delay, callback, *args, **kwargs)

        monkeypatch.setattr(aiogp, "AioReader", make_reader)
        monkeypatch.setattr(gpio, "time", self.time)
        monkeypatch.setattr(loop, "call_later", capture_call_later)

    @property
    def reader(self) -> _FakeReader:
        return self.__readers[0]

    def wake_up(self, index: int) -> None:
        (callback, args) = self.__wakeups[index]
        callback(*args)

    async def change(self, pin: int, state: bool, now: (int | None)=None) -> tuple[bool, bool, bool, bool]:
        if now is not None:
            self.time.now = now
        count = len(self.states)
        self.reader.set(pin, state)
        await _wait_until(lambda: len(self.states) > count)
        return self.states[-1]

    async def blink(self, times: list[int]) -> tuple[bool, bool, bool, bool]:
        for ts in times:
            await self.change(24, (not self.reader.get(24)), ts)
        return self.states[-1]


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async def wait() -> None:
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(wait(), timeout=1)


async def _spin() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@contextlib.asynccontextmanager
async def _run_plugin(monkeypatch: pytest.MonkeyPatch, **override: Any) -> AsyncGenerator[tuple[gpio.Plugin, _Env]]:
    before = asyncio.all_tasks()
    env = _Env(monkeypatch)
    plugin = gpio.Plugin(make_config({}, {
        "power_led_debounce": 0,
        "hdd_led_debounce": 0,
        **override,
    }, gpio.Plugin.get_plugin_options()))

    async def poll() -> None:
        async for state in plugin.poll_state():
            leds = state["leds"]
            env.states.append((leds["power"], leds["hdd"], leds["power_blink"], leds["power_blink_regular"]))

    task = asyncio.create_task(poll())
    try:
        yield (plugin, env)
    finally:
        # The debounce consumers run forever, stop them like the event loop does on exit.
        # Let the loop create the scheduled ones first.
        await asyncio.sleep(0)
        tasks = [task, *(asyncio.all_tasks() - before - {task})]
        for other in tasks:
            other.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert not (asyncio.all_tasks() - before)
        if isinstance(results[0], Exception):
            raise results[0]  # The poller has failed


# =====
@pytest.mark.asyncio
async def test_ok__state(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_plugin(monkeypatch, power_led_debounce=0.1, hdd_led_debounce=0.1) as (plugin, env):
        assert await plugin.get_state() == {
            "enabled": True,
            "busy": False,
            "acts": {"power": False, "reset": False},
            "leds": {"power": False, "hdd": False, "power_blink": False, "power_blink_regular": False},
        }
        hook = env.reader.pins[24].on_change
        assert hook is not None
        assert env.reader.pins == {
            24: aiogp.AioReaderPinParams(False, 0.1, hook),
            22: aiogp.AioReaderPinParams(False, 0.1),
        }


@pytest.mark.asyncio
async def test_ok__state__disabled() -> None:
    plugin = DisabledPlugin(make_config({}, {}, DisabledPlugin.get_plugin_options()))
    assert (await plugin.get_state())["leds"] == {"power": False, "hdd": False, "power_blink": False, "power_blink_regular": False}


@pytest.mark.asyncio
async def test_ok__shared_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_plugin(monkeypatch, hdd_led_pin=24, hdd_led_inverted=True, hdd_led_debounce=0.5) as (_, env):
        # As before, the HDD params win, and the power LED is hooked on them
        hook = env.reader.pins[24].on_change
        assert hook is not None
        assert env.reader.pins == {24: aiogp.AioReaderPinParams(True, 0.5, hook)}


@pytest.mark.asyncio
async def test_ok__power_blink(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_plugin(monkeypatch) as (plugin, env):
        assert await env.blink([0, 500 * _MS]) == (False, False, False, False)
        assert await env.change(22, True) == (False, True, False, False)
        assert await env.blink([1000 * _MS]) == (True, True, True, False)
        assert await env.blink([1500 * _MS, 2000 * _MS]) == (True, True, True, True)

        assert env.timers == [3.1] * 5
        env.time.now = 5 * _SEC
        assert (await plugin.get_state())["leds"]["power_blink_regular"]
        env.time.now = 5 * _SEC + 1
        assert not (await plugin.get_state())["leds"]["power_blink"]


@pytest.mark.asyncio
async def test_ok__power_blink__without_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_plugin(monkeypatch) as (plugin, env):
        # The clock is not needed while the flags are empty or false
        env.time.fail = True
        assert (await plugin.get_state())["leds"]["power_blink"] is False
        env.time.fail = False
        await env.blink([0, 500 * _MS])
        env.time.fail = True
        assert (await plugin.get_state())["leds"]["power_blink"] is False


@pytest.mark.asyncio
async def test_ok__power_blink__expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_plugin(monkeypatch) as (_, env):
        assert await env.blink([0, 500 * _MS, 1000 * _MS, 1500 * _MS, 2000 * _MS]) == (True, False, True, True)
        assert env.timers == [3.1] * 5

        # The old wake-ups come before the deadline of the last change: nothing to send
        env.time.now = 4600 * _MS
        for index in range(4):
            env.wake_up(index)
        await _spin()
        assert len(env.states) == 5

        # The last one comes after the deadline: the flags are dropped without any GPIO change
        env.time.now = 5100 * _MS
        env.wake_up(4)
        await _wait_until(lambda: len(env.states) == 6)
        assert env.states[-1] == (True, False, False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_on", ["clock", "timer"])
async def test_fail__power_blink__hook(monkeypatch: pytest.MonkeyPatch, fail_on: str) -> None:
    async with _run_plugin(monkeypatch) as (_, env):
        assert await env.blink([0, 500 * _MS, 1000 * _MS, 1500 * _MS, 2000 * _MS]) == (True, False, True, True)

        if fail_on == "clock":
            env.time.fail = True
        else:
            env.fail_timer = True
        # The power LED change is still sent at once by the existing notification, without stale flags.
        # In the clock case, this also means that the clock is not read for the empty state.
        assert await env.blink([2500 * _MS]) == (False, False, False, False)
        assert await env.change(22, True) == (False, True, False, False)

        env.time.fail = False
        env.fail_timer = False
        assert await env.blink([3000 * _MS, 3500 * _MS]) == (False, True, False, False)
        assert await env.blink([4000 * _MS]) == (True, True, True, False)
        assert await env.blink([4500 * _MS, 5000 * _MS]) == (True, True, True, True)
