"""Local (LAN) connection to HomeWhiz Wi-Fi modules.

Some HomeWhiz Wi-Fi modules (confirmed on Arcelik/Beko air conditioner Wi-Fi
kits) run a plain-text JSON TCP server on the local network, port 1906, with
no TLS and no authentication. It speaks the same messages the cloud uses:

- device -> client: {"type":"statereported","wfa":[...]}
- client -> device: {"type":"fread"} forces a state report
- client -> device: {"type":"write","prm":"[<index>,<value>]"}
- device -> client on a bad request: {"rsp":"err","type":"invalidcommand"}

The wfa array starts at byte 26 of the appliance data, the same as the
cloud shadow's default wfaStartOffset, so the existing controls work as-is.
"""

import asyncio
import contextlib
import json
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, LOCAL_DEFAULT_PORT
from .homewhiz import Command, HomewhizCoordinator

_LOGGER: logging.Logger = logging.getLogger(__package__)

WFA_START_OFFSET = 26
FORCE_READ_INTERVAL = 60.0
RECONNECT_DELAYS = (5.0, 10.0, 30.0, 60.0)
CONNECT_TIMEOUT = 10.0
# The device pushes in bursts with gaps of up to ~30 s; a read timeout well
# above the force-read interval means the link is dead, not just quiet.
READ_TIMEOUT = FORCE_READ_INTERVAL * 2 + 30.0

_decoder = json.JSONDecoder()


def split_messages(buffer: str) -> tuple[list[dict[str, Any]], str]:
    """Split back-to-back JSON objects from the stream.

    The device sends objects with no delimiter, sometimes several in one
    TCP segment and sometimes one object across two segments. Returns the
    complete objects and the unparsed remainder.
    """
    messages: list[dict[str, Any]] = []
    rest = buffer
    while True:
        rest = rest.lstrip()
        if not rest:
            return messages, ""
        if rest[0] != "{":
            # Garbage before the next object: skip to the next "{".
            next_obj = rest.find("{")
            if next_obj == -1:
                return messages, ""
            rest = rest[next_obj:]
        try:
            obj, end = _decoder.raw_decode(rest)
        except json.JSONDecodeError:
            return messages, rest
        if isinstance(obj, dict):
            messages.append(obj)
        rest = rest[end:]


def message_to_data(message: dict[str, Any]) -> bytearray | None:
    """Turn a statereported message into the appliance byte array."""
    if message.get("type") != "statereported":
        return None
    wfa = message.get("wfa")
    if not isinstance(wfa, list):
        return None
    return bytearray([0] * WFA_START_OFFSET + [int(v) & 0xFF for v in wfa])


def write_message(command: Command) -> bytes:
    return json.dumps(
        {"type": "write", "prm": f"[{command.index},{command.value}]"}
    ).encode()


FORCE_READ_MESSAGE = json.dumps({"type": "fread"}).encode()


class HomewhizLocalUpdateCoordinator(HomewhizCoordinator):
    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        entry: ConfigEntry,
        port: int = LOCAL_DEFAULT_PORT,
    ) -> None:
        self._host = host
        self._port = port
        self._entry = entry
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._run_task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self.alive = True
        super().__init__(hass, _LOGGER, name=DOMAIN)

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> bool:
        """Start the background connection loop."""
        if self._run_task is None or self._run_task.done():
            self._run_task = self._entry.async_create_background_task(
                self.hass, self._run(), f"homewhiz local {self._host}"
            )
        return True

    async def _run(self) -> None:
        attempt = 0
        while self.alive:
            try:
                await self._open()
                attempt = 0
                await self._session()
            except asyncio.CancelledError:
                raise
            except (OSError, TimeoutError) as e:
                _LOGGER.debug("Local connection to %s failed: %s", self._host, e)
            except Exception:
                _LOGGER.exception("Unexpected error on local connection")
            await self._close()
            if not self.alive:
                return
            self.async_update_listeners()  # entities go unavailable
            delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    async def _open(self) -> None:
        _LOGGER.info("Connecting to %s:%s", self._host, self._port)
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, self._port), CONNECT_TIMEOUT
        )
        _LOGGER.info("Connected to %s:%s", self._host, self._port)

    async def _session(self) -> None:
        assert self._reader is not None
        await self.force_read()
        poll = self._entry.async_create_background_task(
            self.hass, self._poll(), f"homewhiz local poll {self._host}"
        )
        buffer = ""
        try:
            while self.alive:
                chunk = await asyncio.wait_for(self._reader.read(4096), READ_TIMEOUT)
                if not chunk:
                    _LOGGER.info("Device %s closed the connection", self._host)
                    return
                buffer += chunk.decode("utf-8", "replace")
                messages, buffer = split_messages(buffer)
                for message in messages:
                    self._handle(message)
                if len(buffer) > 65536:
                    _LOGGER.warning("Dropping unparsable local data")
                    buffer = ""
        finally:
            poll.cancel()

    async def _poll(self) -> None:
        while self.alive:
            await asyncio.sleep(FORCE_READ_INTERVAL)
            await self.force_read()

    def _handle(self, message: dict[str, Any]) -> None:
        data = message_to_data(message)
        if data is not None:
            _LOGGER.debug("State received: %s", data)
            self.async_set_updated_data(data)
        elif message.get("rsp") == "err":
            _LOGGER.warning("Device %s rejected a request: %s", self._host, message)
        else:
            _LOGGER.debug("Message received: %s", message)

    async def _send(self, payload: bytes) -> None:
        if not self.is_connected:
            _LOGGER.debug("Cannot send: local connection not available")
            return
        assert self._writer is not None
        async with self._write_lock:
            try:
                self._writer.write(payload)
                await self._writer.drain()
            except OSError as e:
                _LOGGER.debug("Send to %s failed: %s", self._host, e)
                self._writer.close()

    async def force_read(self, *args: Any) -> None:
        await self._send(FORCE_READ_MESSAGE)

    async def send_command(self, command: Command) -> None:
        _LOGGER.debug("Sending command %s:%s", command.index, command.value)
        await self._send(write_message(command))
        # Let the device apply the command before reading it back.
        await asyncio.sleep(0.5)
        await self.force_read()

    async def _close(self) -> None:
        writer, self._writer, self._reader = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def kill(self) -> None:
        self.alive = False
        if self._run_task is not None:
            self._run_task.cancel()
            self._run_task = None
        await self._close()
