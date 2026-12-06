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
import copy
import dataclasses
import time

from typing import Final
from typing import AsyncGenerator

import gpiod

from ...logging import get_logger

from ... import aiotools
from ... import aiogp

from ...yamlconf import Section
from ...yamlconf import Option

from ...validators.basic import valid_bool
from ...validators.basic import valid_float_f0
from ...validators.basic import valid_float_f01
from ...validators.os import valid_abs_path
from ...validators.hw import valid_gpio_pin

from . import AtxIsBusyError
from . import BaseAtx


# =====
_BLINK_MAX_PHASE_NS = 3_000_000_000  # The longest observed ON or OFF phase, also the lifetime of the flags
_BLINK_TOLERANCE_NS = 100_000_000  # The max difference between two observed phases of the same kind
_BLINK_NOTIFY_DELAY = 3.1  # Seconds, wakes up poll_state() a bit after the flags have expired


@dataclasses.dataclass(frozen=True)
class _PowerBlink:
    edges:    tuple[int, ...]
    blink:    bool
    regular:  bool
    deadline: int

    @classmethod
    def make(cls, prev: "_PowerBlink | None", now: int) -> "_PowerBlink":
        edges: tuple[int, ...] = ()
        if prev is not None and 0 < now - prev.edges[-1] <= _BLINK_MAX_PHASE_NS:
            edges = prev.edges[-4:]
        edges = (*edges, now)
        phases = [end - begin for (begin, end) in zip(edges, edges[1:])]
        return cls(
            edges=edges,
            blink=(len(edges) >= 3),
            regular=(
                len(phases) == 4
                and abs(phases[0] - phases[2]) <= _BLINK_TOLERANCE_NS
                and abs(phases[1] - phases[3]) <= _BLINK_TOLERANCE_NS
            ),
            deadline=(now + _BLINK_MAX_PHASE_NS),
        )


# =====
class Plugin(BaseAtx):  # pylint: disable=too-many-instance-attributes
    def __init__(self, c: Section) -> None:
        super().__init__(c)

        self.__device_path: Final[str] = c.device

        self.__power_led_pin:    Final[int] = c.power_led_pin
        self.__hdd_led_pin:      Final[int] = c.hdd_led_pin
        self.__power_switch_pin: Final[int] = c.power_switch_pin
        self.__reset_switch_pin: Final[int] = c.reset_switch_pin

        self.__click_delay:      Final[float] = c.click_delay
        self.__long_click_delay: Final[float] = c.long_click_delay

        self.__notifier = aiotools.AioNotifier()
        self.__power_region = aiotools.AioExclusiveRegion(AtxIsBusyError, self.__notifier)
        self.__reset_region = aiotools.AioExclusiveRegion(AtxIsBusyError, self.__notifier)

        self.__line_req: (gpiod.LineRequest | None) = None

        self.__power_blink: (_PowerBlink | None) = None

        self.__reader = aiogp.AioReader(
            path=self.__device_path,
            consumer="kvmd::atx",
            pins=self.__hook_power_led({
                c.power_led_pin: aiogp.AioReaderPinParams(c.power_led_inverted, c.power_led_debounce),
                c.hdd_led_pin: aiogp.AioReaderPinParams(c.hdd_led_inverted, c.hdd_led_debounce),
            }),
            notifier=self.__notifier,
        )

    @classmethod
    def get_plugin_options(cls) -> dict:
        return {
            "device": Option("/dev/kvmd-gpio", type=valid_abs_path),

            "power_led_pin":      Option(24,    type=valid_gpio_pin),
            "power_led_inverted": Option(False, type=valid_bool),
            "power_led_debounce": Option(0.1,   type=valid_float_f0),

            "hdd_led_pin":      Option(22,    type=valid_gpio_pin),
            "hdd_led_inverted": Option(False, type=valid_bool),
            "hdd_led_debounce": Option(0.1,   type=valid_float_f0),

            "power_switch_pin": Option(23,  type=valid_gpio_pin),
            "reset_switch_pin": Option(27,  type=valid_gpio_pin),
            "click_delay":      Option(0.1, type=valid_float_f01),
            "long_click_delay": Option(5.5, type=valid_float_f01),
        }

    async def sysprep(self) -> None:
        assert self.__line_req is None
        self.__line_req = gpiod.request_lines(
            self.__device_path,
            consumer="kvmd::atx",
            config={
                (self.__power_switch_pin, self.__reset_switch_pin): gpiod.LineSettings(
                    direction=gpiod.line.Direction.OUTPUT,
                    output_value=gpiod.line.Value(False),
                ),
            },
        )

    async def get_state(self) -> dict:
        power_busy = self.__power_region.is_busy()
        reset_busy = self.__reset_region.is_busy()
        (power_blink, power_blink_regular) = self.__get_power_blink()
        return {
            "enabled": True,
            "busy": (power_busy or reset_busy),
            "acts": {
                "power": power_busy,
                "reset": reset_busy,
            },
            "leds": {
                "power": self.__reader.get(self.__power_led_pin),
                "hdd": self.__reader.get(self.__hdd_led_pin),
                "power_blink": power_blink,
                "power_blink_regular": power_blink_regular,
            },
        }

    async def trigger_state(self) -> None:
        self.__notifier.notify(1)

    async def poll_state(self) -> AsyncGenerator[dict]:
        prev: dict = {}
        while True:
            if (await self.__notifier.wait()) > 0:
                prev = {}
            new = await self.get_state()
            if new != prev:
                prev = copy.deepcopy(new)
                yield new

    async def systask(self) -> None:
        await self.__reader.poll()

    async def cleanup(self) -> None:
        if self.__line_req:
            try:
                self.__line_req.release()
            except Exception:
                pass

    # =====

    async def power_on(self, wait: bool) -> None:
        if not (await self.__get_power()):
            await self.click_power(wait)

    async def power_off(self, wait: bool) -> None:
        if (await self.__get_power()):
            await self.click_power(wait)

    async def power_off_hard(self, wait: bool) -> None:
        if (await self.__get_power()):
            await self.click_power_long(wait)

    async def power_reset_hard(self, wait: bool) -> None:
        if (await self.__get_power()):
            await self.click_reset(wait)

    # =====

    async def click_power(self, wait: bool) -> None:
        await self.__click("power", self.__power_region, self.__power_switch_pin, self.__click_delay, wait)

    async def click_power_long(self, wait: bool) -> None:
        await self.__click("power_long", self.__power_region, self.__power_switch_pin, self.__long_click_delay, wait)

    async def click_reset(self, wait: bool) -> None:
        await self.__click("reset", self.__reset_region, self.__reset_switch_pin, self.__click_delay, wait)

    # =====

    async def __get_power(self) -> bool:
        return (await self.get_state())["leds"]["power"]

    @aiotools.atomic_fg
    async def __click(self, name: str, region: aiotools.AioExclusiveRegion, pin: int, delay: float, wait: bool) -> None:
        if wait:
            with region:
                await self.__inner_click(name, pin, delay)
        else:
            await aiotools.run_region_task(
                f"Can't perform ATX {name} click or operation was not completed",
                region, self.__inner_click, name, pin, delay,
            )

    @aiotools.atomic_fg
    async def __inner_click(self, name: str, pin: int, delay: float) -> None:
        assert self.__line_req
        try:
            self.__line_req.set_value(pin, gpiod.line.Value(True))
            await asyncio.sleep(delay)
        finally:
            self.__line_req.set_value(pin, gpiod.line.Value(False))
            await asyncio.sleep(1)
        get_logger(0).info("Clicked ATX button %r", name)

    def __hook_power_led(self, pins: dict[int, aiogp.AioReaderPinParams]) -> dict[int, aiogp.AioReaderPinParams]:
        # If the HDD LED shares the pin, its params win as before, so hook the params actually used
        pin = self.__power_led_pin
        return {**pins, pin: dataclasses.replace(pins[pin], on_change=self.__on_power_led_change)}

    def __on_power_led_change(self) -> None:
        # Drop the state first: if anything below fails, neither stale nor wrong flags can be reported.
        # The power LED change itself has already been notified by aiogp.
        prev = self.__power_blink
        self.__power_blink = None
        blink = _PowerBlink.make(prev, time.monotonic_ns())
        asyncio.get_running_loop().call_later(_BLINK_NOTIFY_DELAY, self.__notifier.notify)
        self.__power_blink = blink

    def __get_power_blink(self) -> tuple[bool, bool]:
        blink = self.__power_blink
        if blink is None or not blink.blink or time.monotonic_ns() > blink.deadline:
            return (False, False)
        return (True, blink.regular)
