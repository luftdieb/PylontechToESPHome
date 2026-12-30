"""Direct RS232 link to the Pylontech console on the Home Assistant host.

Fixed console parameters: 115200 baud, 8 data bits, no parity, 1 stop bit and
no flow control. Uses ``pyserial-asyncio`` so reading and writing stay on the
event loop.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress

import serial_asyncio

from . import protocol
from .bridge import PylontechBridgeBase, PylontechConnectionError
from .const import (
    CONNECT_TIMEOUT,
    CONSOLE_BAUD,
    LOGGER,
    LOGIN_COMMAND,
    SERIAL_BYTESIZE,
    SERIAL_PARITY,
    SERIAL_STOPBITS,
    WAKE_BAUD,
)


class PylontechSerialBridge(PylontechBridgeBase):
    """Talk to one Pylontech stack through a local serial port."""

    def __init__(self, port: str, sync_time: bool = False) -> None:
        super().__init__(port, sync_time=sync_time)
        self._port = port
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._reconnect_lock = asyncio.Lock()

    @property
    def port(self) -> str:
        return self._port

    @staticmethod
    def _serial_kwargs(baudrate: int) -> dict[str, object]:
        return {
            "baudrate": baudrate,
            "bytesize": SERIAL_BYTESIZE,
            "parity": SERIAL_PARITY,
            "stopbits": SERIAL_STOPBITS,
            "xonxoff": False,
            "rtscts": False,
            "dsrdtr": False,
        }

    async def async_start(self) -> None:
        """Open the serial port and wait for the initial console login attempt."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await self._connect()
        except TimeoutError as err:
            await self.async_stop()
            raise PylontechConnectionError(
                f"Timed out opening serial port {self._port}"
            ) from err
        except PylontechConnectionError:
            await self._close_transport()
            raise

    async def async_stop(self) -> None:
        async with self._reconnect_lock:
            await self._close_transport()

    async def _ensure_connected(self) -> None:
        if self.available:
            return
        async with self._reconnect_lock:
            if self.available:
                return
            await self._connect()

    async def _connect(self) -> None:
        await self._close_transport()
        try:
            await self._open_transport(CONSOLE_BAUD)
        except Exception as err:  # noqa: BLE001 - pyserial raises several types
            await self._close_transport()
            raise PylontechConnectionError(
                f"Could not open serial port {self._port}: {err}"
            ) from err
        self._buf.clear()
        await self._login_and_sync()
        if self._writer is None or (
            self._reader_task is not None and self._reader_task.done()
        ):
            await self._close_transport()
            raise PylontechConnectionError(
                f"Serial port {self._port} closed while connecting"
            )
        self._connected.set()
        LOGGER.debug("%s: serial bridge ready (%d 8N1)", self._port, CONSOLE_BAUD)

    async def _open_transport(self, baudrate: int) -> None:
        reader, writer = await serial_asyncio.open_serial_connection(
            url=self._port, **self._serial_kwargs(baudrate)
        )
        self._writer = writer
        self._reader_task = asyncio.create_task(self._read_loop(reader))

    async def _close_transport(self) -> None:
        self._connected.clear()
        task = self._reader_task
        self._reader_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        writer = self._writer
        self._writer = None
        if writer is not None:
            with suppress(Exception):
                writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                data = await reader.read(1024)
                if not data:
                    break
                self._feed(data)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - serial link went away
            LOGGER.debug("%s: serial read failed: %s", self._port, err)
        finally:
            if self._reader_task is asyncio.current_task():
                self._reader_task = None
                self._connected.clear()
                writer = self._writer
                self._writer = None
                if writer is not None:
                    with suppress(Exception):
                        writer.close()
                LOGGER.debug("%s: serial link lost", self._port)

    async def _write(self, data: bytes) -> None:
        writer = self._writer
        if writer is None:
            raise PylontechConnectionError("bridge not connected")
        try:
            writer.write(data)
            await writer.drain()
        except (OSError, ConnectionError, RuntimeError) as err:
            self._connected.clear()
            if self._writer is writer:
                self._writer = None
            with suppress(Exception):
                writer.close()
            raise PylontechConnectionError(f"serial write failed: {err}") from err

    async def async_command(self, command: str, timeout: float = 6.0) -> str:
        await self._ensure_connected()
        return await super().async_command(command, timeout)

    async def async_commands(
        self, commands: list[str], timeout: float = 6.0
    ) -> list[str]:
        await self._ensure_connected()
        return await super().async_commands(commands, timeout)

    async def async_wake(self) -> None:
        """Send the 1200-baud wake frame on a local serial port."""
        await self._ensure_connected()
        async with self._lock:
            LOGGER.info("%s: sending 1200-baud wake frame", self._port)
            await self._close_transport()
            try:
                _, writer = await serial_asyncio.open_serial_connection(
                    url=self._port, **self._serial_kwargs(WAKE_BAUD)
                )
                try:
                    writer.write(protocol.WAKE_FRAME)
                    await writer.drain()
                    await asyncio.sleep(1.0)  # let the 22-byte frame clock out
                finally:
                    with suppress(Exception):
                        writer.close()
                    with suppress(Exception):
                        await writer.wait_closed()
            except Exception as err:  # noqa: BLE001 - serial errors vary
                raise PylontechConnectionError(
                    f"Could not send wake frame on {self._port}: {err}"
                ) from err
            await asyncio.sleep(0.5)
            try:
                await self._open_transport(CONSOLE_BAUD)
            except Exception as err:  # noqa: BLE001
                await self._close_transport()
                raise PylontechConnectionError(
                    f"Could not reopen serial port {self._port}: {err}"
                ) from err
            self._buf.clear()
            try:
                await self._raw_command("", timeout=1.5)
                await self._raw_command(LOGIN_COMMAND, timeout=4.0)
            except Exception as err:  # noqa: BLE001 - best effort
                LOGGER.debug("%s: post-wake login failed: %s", self._port, err)
            if self._writer is None or (
                self._reader_task is not None and self._reader_task.done()
            ):
                await self._close_transport()
                raise PylontechConnectionError(
                    f"Serial port {self._port} closed after wake"
                )
            self._connected.set()
