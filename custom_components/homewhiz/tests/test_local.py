"""Tests for the local (LAN) Wi-Fi coordinator.

The coordinator is built without DataUpdateCoordinator.__init__ and talks to
a fake device served by asyncio on 127.0.0.1, so the real socket code runs.
"""

# ruff: noqa: SLF001

import asyncio
import json
from typing import Any
from unittest.mock import Mock

from custom_components.homewhiz.homewhiz import Command
from custom_components.homewhiz.local import (
    HomewhizLocalUpdateCoordinator,
    message_to_data,
    split_messages,
    write_message,
)


def test_split_back_to_back_objects() -> None:
    messages, rest = split_messages('{"type":"pong"}{"type":"statereported","wfa":[1]}')
    assert messages == [{"type": "pong"}, {"type": "statereported", "wfa": [1]}]
    assert rest == ""


def test_split_keeps_a_partial_object() -> None:
    messages, rest = split_messages('{"type":"pong"} {"type":"statere')
    assert messages == [{"type": "pong"}]
    assert rest == '{"type":"statere'
    messages, rest = split_messages(rest + 'ported","wfa":[2]}')
    assert messages == [{"type": "statereported", "wfa": [2]}]
    assert rest == ""


def test_split_skips_garbage_between_objects() -> None:
    messages, rest = split_messages('\x00\r\n{"type":"pong"}xx')
    assert messages == [{"type": "pong"}]
    assert rest == ""


def test_statereported_is_padded_to_the_wfa_offset() -> None:
    data = message_to_data({"type": "statereported", "wfa": [7, 60]})
    assert data == bytearray([0] * 26 + [7, 60])


def test_other_messages_carry_no_state() -> None:
    assert message_to_data({"rsp": "err", "type": "invalidcommand"}) is None
    assert message_to_data({"type": "statereported"}) is None


def test_write_message_matches_the_cloud_format() -> None:
    assert json.loads(write_message(Command(35, 58))) == {
        "type": "write",
        "prm": "[35,58]",
    }


class _FakeDevice:
    """Speaks the module's protocol: answers fread and records writes."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.wfa = [0] * 40
        self.server: asyncio.Server | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        buffer = ""
        while chunk := await reader.read(4096):
            messages, buffer = split_messages(buffer + chunk.decode())
            for message in messages:
                self.received.append(message)
                if message["type"] == "write":
                    index, value = json.loads(message["prm"])
                    self.wfa[index - 26] = value
                    continue
                if message["type"] != "fread":
                    writer.write(b'{"rsp":"err", "type":"invalidcommand"}')
                    continue
                state = json.dumps({"type": "statereported", "wfa": self.wfa})
                # Split one object over two writes, like the real module can.
                writer.write(state[:10].encode())
                await writer.drain()
                writer.write(state[10:].encode())
            await writer.drain()
        writer.close()


def _make_coordinator(port: int) -> tuple[HomewhizLocalUpdateCoordinator, list]:
    updates: list[bytearray | None] = []
    coord = object.__new__(HomewhizLocalUpdateCoordinator)
    coord._host = "127.0.0.1"
    coord._port = port
    coord._reader = None
    coord._writer = None
    coord._run_task = None
    coord._write_lock = asyncio.Lock()
    coord.alive = True
    coord.hass = Mock()
    entry = Mock()
    entry.async_create_background_task = lambda hass, coro, name: (
        asyncio.get_running_loop().create_task(coro)
    )
    coord._entry = entry
    coord.async_set_updated_data = updates.append  # type: ignore[method-assign,assignment]
    coord.async_update_listeners = Mock()  # type: ignore[method-assign,assignment]
    return coord, updates


async def _wait_for(predicate: Any, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def test_reads_state_and_writes_commands() -> None:
    async def scenario() -> None:
        device = _FakeDevice()
        port = await device.start()
        coord, updates = _make_coordinator(port)

        await coord.connect()
        await _wait_for(lambda: len(updates) >= 1)
        assert coord.is_connected
        assert updates[0] == bytearray([0] * 26 + [0] * 40)

        await coord.send_command(Command(35, 58))
        await _wait_for(lambda: updates[-1][35] == 58)
        assert {"type": "write", "prm": "[35,58]"} in device.received

        await coord.kill()
        assert not coord.is_connected
        assert device.server is not None
        device.server.close()

    asyncio.run(scenario())


def test_send_without_connection_is_a_no_op() -> None:
    async def scenario() -> None:
        coord, _ = _make_coordinator(1)
        await coord._send(b"{}")  # must not raise
        assert not coord.is_connected

    asyncio.run(scenario())
