# ========================================================================== #
#                                                                            #
#    KVMD - The main PiKVM daemon.                                           #
#                                                                            #
#    Copyright (C) 2018-2024  Maxim Devaev <mdevaev@gmail.com>               #
#                  2021-2021  Sebastian Goscik <sebastian.goscik@live.co.uk> #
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


import re
import multiprocessing
import errno
import time

from typing import Final
from typing import Callable
from typing import Any

import serial

from ...logging import get_logger

from ... import aiotools
from ... import aiomulti

from ...yamlconf import Section
from ...yamlconf import Option

from ...validators.basic import valid_number
from ...validators.basic import valid_float_f01
from ...validators.os import valid_abs_path
from ...validators.hw import valid_tty_speed

from . import GpioDriverOfflineError
from . import BaseUserGpioDriver


# =====
class Plugin(BaseUserGpioDriver):  # pylint: disable=too-many-instance-attributes
    def __init__(
        self,
        instance_name: str,
        notifier: aiotools.AioNotifier,
        c: Section,
    ) -> None:

        super().__init__(instance_name, notifier, c)

        self.__device_path:  Final[str]   = c.device
        self.__speed:        Final[int]   = c.speed
        self.__read_timeout: Final[float] = c.read_timeout
        self.__protocol:     Final[int]   = c.protocol  # https://github.com/pikvm/kvmd/pull/158

        self.__ctl_q: aiomulti.AioMpQueue[int] = aiomulti.AioMpQueue()
        self.__channel_q: aiomulti.AioMpQueue[int | None] = aiomulti.AioMpQueue()
        self.__channel: (int | None) = -1

        self.__proc = aiomulti.AioMpProcess(f"gpio-xh-hk4401-{self._instance_name}", self.__serial_worker)
        self.__stop_event = multiprocessing.Event()

    @classmethod
    def get_plugin_options(cls) -> dict:
        return {
            "device":       Option("",    type=valid_abs_path),
            "speed":        Option(19200, type=valid_tty_speed),
            "read_timeout": Option(2.0,   type=valid_float_f01),
            "protocol":     Option(1,     type=valid_number.mk(min=1, max=3)),
        }

    @classmethod
    def get_pin_validator(cls) -> Callable[[Any], Any]:
        return valid_number.mk(min=0, max=7, name="XH-HK4401 channel")

    async def prepare(self) -> None:
        self.__proc.start()

    async def run(self) -> None:
        while True:
            (got, channel) = await self.__channel_q.async_fetch_last(1)
            if got and self.__channel != channel:
                self.__channel = channel
                self._notifier.notify()

    async def cleanup(self) -> None:
        if self.__proc.is_alive():
            self.__stop_event.set()
            await self.__proc.async_join()

    async def read(self, pin: str) -> bool:
        if not self.__is_online():
            raise GpioDriverOfflineError(self)
        return (self.__channel == int(pin))

    async def write(self, pin: str, state: bool) -> None:
        if not self.__is_online():
            raise GpioDriverOfflineError(self)
        if state:
            self.__ctl_q.put_nowait(int(pin))

    # =====

    def __is_online(self) -> bool:
        return (
            self.__proc.is_alive()
            and self.__channel is not None
        )

    def __serial_worker(self) -> None:
        logger = get_logger(0)
        while not self.__stop_event.is_set():
            try:
                with self.__get_serial() as tty:
                    data = b""
                    self.__channel_q.put_nowait(-1)

                    # Wait for first port heartbeat to set correct channel (~2 sec max).
                    # Only for the classic switch with protocol version 1.
                    while self.__protocol == 1:
                        (channel, data) = self.__recv_channel(tty, data)
                        if channel is not None:
                            self.__channel_q.put_nowait(channel)
                            break

                    while not self.__stop_event.is_set():
                        (channel, data) = self.__recv_channel(tty, data)
                        if channel is not None:
                            self.__channel_q.put_nowait(channel)

                        (got, channel) = self.__ctl_q.fetch_last(0.1)
                        if got:
                            assert channel is not None
                            self.__send_channel(tty, channel)
                            if self.__protocol == 2:
                                self.__channel_q.put_nowait(channel)

            except Exception as ex:
                self.__channel_q.put_nowait(None)
                if isinstance(ex, serial.SerialException) and ex.errno == errno.ENOENT:  # pylint: disable=no-member
                    logger.error("Missing %s serial device: %s", self, self.__device_path)
                else:
                    logger.exception("Unexpected %s error", self)
                time.sleep(1)

    def __get_serial(self) -> serial.Serial:
        return serial.Serial(self.__device_path, self.__speed, timeout=self.__read_timeout)

    def __gen_channel_switch_response(self) -> bytes:
        if self.__protocol == 1:
            return b"AG0([1-4])gA"
        if self.__protocol == 2:
            return b"G0([1-4])gA\x00"
        return b"G0([1-8])gA"

    def __gen_channel_switch_cmd(self, channel: int) -> bytes:
        if self.__protocol == 3:
            # Protocol 3 = xh_hk4401-compatible device with 8 ports
            assert 0 <= channel <= 7
        else:
            assert 0 <= channel <= 3

        port = channel + 1
        if self.__protocol == 1:
            return f"SW{port}\r\nAG{port:02d}gA".encode()
        if self.__protocol == 2:
            return f"G{port:02d}gA\x00".encode()
        return f"SW{port}\r\n".encode()

    def __parse_channel_response(self, data: bytes) -> tuple[(int | None), bytes]:
        channel: (int | None) = None

        found = list(re.finditer(self.__gen_channel_switch_response(), data))
        if found:
            last = found[-1]
            try:
                channel = int(last[1]) - 1
            except ValueError:
                pass
            data = data[last.end(0):]
        return (channel, data)

    def __recv_channel(self, tty: serial.Serial, data: bytes) -> tuple[(int | None), bytes]:
        if tty.in_waiting:
            data += tty.read_all()
        return self.__parse_channel_response(data)

    def __send_channel(self, tty: serial.Serial, channel: int) -> None:
        tty.write(self.__gen_channel_switch_cmd(channel))
        tty.flush()

    def __str__(self) -> str:
        return f"XH-HK4401({self._instance_name})"

    __repr__ = __str__
