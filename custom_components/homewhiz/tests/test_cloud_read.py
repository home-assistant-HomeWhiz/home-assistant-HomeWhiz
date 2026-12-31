"""Tests for reading the state from the cloud appliance itself.

The real coordinator methods run against a fake MQTT connection. An appliance
that answers is simulated by handing its message to handle_notify().
"""

# ruff: noqa: SLF001

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from dacite import from_dict

from custom_components.homewhiz.api import ApplianceContents, IdExchangeResponse
from custom_components.homewhiz.appliance_config import ApplianceConfiguration
from custom_components.homewhiz.binary_sensor import (
    HomeWhizConnectivitySensor,
    async_setup_entry,
)
from custom_components.homewhiz.bluetooth import HomewhizBluetoothUpdateCoordinator
from custom_components.homewhiz.cloud import (
    MAX_UNANSWERED_READS,
    READ_AFTER_COMMAND_DELAY,
    HomewhizCloudUpdateCoordinator,
)
from custom_components.homewhiz.config_flow import EntryData
from custom_components.homewhiz.const import DOMAIN
from custom_components.homewhiz.homewhiz import Command

STORED = "$aws/things/ABC/shadow/get/accepted"
WRITTEN = "$aws/things/ABC/shadow/update/accepted"
STATE = '{"state": {"reported": {"wfaStartOffset": "26", "wfa": [1, 2]}}}'
FIXTURES = Path(__file__).parent / "fixtures"


def _coordinator(appliance_id: str = "ABC", *, connected: bool = True) -> Any:
    coordinator = HomewhizCloudUpdateCoordinator.__new__(HomewhizCloudUpdateCoordinator)
    coordinator._appliance_id = appliance_id
    coordinator._is_tuya = appliance_id.startswith("T")
    coordinator._is_connected = connected
    coordinator._mqtt = MagicMock()
    coordinator._connection = MagicMock()
    coordinator._connection.publish.return_value = [MagicMock(), 1]
    coordinator._update_timer_task = None
    coordinator._command_read_timer = None
    coordinator._unanswered_reads = 0
    coordinator.appliance_answers = None
    coordinator.hass = MagicMock()
    coordinator.hass.loop.call_soon_threadsafe = lambda func, *args: func(*args)
    coordinator.async_set_updated_data = Mock()  # type: ignore[method-assign]
    coordinator.async_update_listeners = Mock()  # type: ignore[method-assign]
    return coordinator


def _published(coordinator: Any) -> list[tuple[str, dict]]:
    return [
        (call.args[0], json.loads(call.args[1]))
        for call in coordinator._connection.publish.call_args_list
    ]


@pytest.mark.parametrize(
    ("appliance_id", "topic", "message"),
    [
        ("ABC", "ABC/command", {"type": "fread"}),
        ("TABC", "TABC/tuyacommand", {"type": "fread", "applianceId": "TABC"}),
    ],
)
def test_force_read_goes_to_the_appliance(
    appliance_id: str, topic: str, message: dict
) -> None:
    coordinator = _coordinator(appliance_id)
    asyncio.run(coordinator.force_read())
    assert _published(coordinator) == [(topic, message)]


def test_poll_reads_the_stored_copy_and_the_appliance() -> None:
    coordinator = _coordinator()
    asyncio.run(coordinator._poll())
    assert _published(coordinator) == [
        ("$aws/things/ABC/shadow/get", {}),
        ("ABC/command", {"type": "fread"}),
    ]


def test_answer_from_the_appliance_marks_it_as_connected() -> None:
    coordinator = _coordinator()
    coordinator.handle_notify(STATE, WRITTEN)
    assert coordinator.appliance_answers is True
    coordinator.async_set_updated_data.assert_called_once_with(
        bytearray([0] * 26 + [1, 2])
    )


def test_stored_copy_updates_the_data_but_is_no_answer() -> None:
    coordinator = _coordinator()
    coordinator.handle_notify(STATE, STORED)
    assert coordinator.appliance_answers is None
    coordinator.async_set_updated_data.assert_called_once()


def test_metadata_without_a_state_is_no_answer() -> None:
    coordinator = _coordinator()
    coordinator.handle_notify('{"state": {"reported": {"connected": true}}}', WRITTEN)
    assert coordinator.appliance_answers is None
    coordinator.async_set_updated_data.assert_not_called()


def test_silent_appliance_is_reported_after_the_missed_reads_and_recovers() -> None:
    coordinator = _coordinator()
    coordinator.handle_notify(STATE, WRITTEN)
    coordinator.async_set_updated_data.reset_mock()

    for _ in range(MAX_UNANSWERED_READS):
        asyncio.run(coordinator._poll())
        # The cloud keeps answering for an appliance that is gone.
        coordinator.handle_notify(STATE, STORED)
        assert coordinator.appliance_answers is True

    asyncio.run(coordinator._poll())
    assert coordinator.appliance_answers is False
    assert not coordinator.is_connected
    assert coordinator.is_cloud_connected
    coordinator.async_update_listeners.assert_called_once_with()

    # The stored copy does not make the old values trustworthy again.
    coordinator.handle_notify(STATE, STORED)
    assert not coordinator.is_connected

    # Reported once, not every minute.
    asyncio.run(coordinator._poll())
    coordinator.async_update_listeners.assert_called_once_with()

    coordinator.handle_notify(STATE, WRITTEN)
    assert coordinator.is_connected
    asyncio.run(coordinator._poll())
    assert coordinator.is_connected


def test_answering_appliance_stays_connected() -> None:
    coordinator = _coordinator()
    for _ in range(5 * MAX_UNANSWERED_READS):
        asyncio.run(coordinator._poll())
        coordinator.handle_notify(STATE, WRITTEN)
    assert coordinator.appliance_answers is True
    coordinator.async_update_listeners.assert_not_called()


def test_our_own_connection_loss_is_not_blamed_on_the_appliance() -> None:
    coordinator = _coordinator(connected=False)
    coordinator.appliance_answers = True
    for _ in range(3 * MAX_UNANSWERED_READS):
        asyncio.run(coordinator._poll())
    assert coordinator.appliance_answers is True
    coordinator._connection.publish.assert_not_called()


def test_quick_commands_share_one_read() -> None:
    coordinator = _coordinator()
    first, second = Mock(), Mock()
    with (
        patch(
            "custom_components.homewhiz.cloud.async_call_later",
            side_effect=[first, second],
        ) as call_later,
        patch("custom_components.homewhiz.cloud.asyncio.sleep", AsyncMock()),
    ):
        asyncio.run(coordinator.send_commands([Command(1, 2), Command(3, 4)]))
    assert _published(coordinator) == [
        ("ABC/command", {"type": "write", "prm": "[1,2]"}),
        ("ABC/command", {"type": "write", "prm": "[3,4]"}),
    ]
    first.assert_called_once_with()
    second.assert_not_called()
    call_later.assert_called_with(
        coordinator.hass, READ_AFTER_COMMAND_DELAY, coordinator.force_read
    )


def test_kill_cancels_the_timers() -> None:
    coordinator = _coordinator()
    poll, command_read = Mock(), Mock()
    coordinator._update_timer_task = poll
    coordinator._command_read_timer = command_read
    asyncio.run(coordinator.kill())
    poll.assert_called_once_with()
    command_read.assert_called_once_with()


def _setup(coordinator: Any) -> list[Any]:
    return [
        entity
        for entity in _entities(coordinator)
        if isinstance(entity, HomeWhizConnectivitySensor)
    ]


def _entities(coordinator: Any) -> list[Any]:
    config = from_dict(
        ApplianceConfiguration,
        json.loads((FIXTURES / "bauknecht-dryer.json").read_text()),
    )
    data = EntryData(
        ids=IdExchangeResponse("ABC"),
        contents=ApplianceContents(config=config, localization={}),
        appliance_info=None,
        cloud_config=None,
    )
    entry = MagicMock(entry_id="connectivity", title="Test")
    hass = MagicMock()
    hass.data = {DOMAIN: {entry.entry_id: coordinator}}
    add_entities = Mock()
    with patch(
        "custom_components.homewhiz.binary_sensor.build_entry_data", return_value=data
    ):
        asyncio.run(async_setup_entry(hass, entry, add_entities))
    return list(add_entities.call_args.args[0])


def test_cloud_appliance_gets_one_connectivity_sensor() -> None:
    coordinator = _coordinator()
    [sensor] = _setup(coordinator)
    assert sensor.unique_id == "Test_appliance_connection"
    assert sensor.is_on is None
    coordinator.appliance_answers = False
    assert sensor.is_on is False
    assert sensor.available is True
    coordinator._is_connected = False
    assert sensor.available is False


def test_silent_appliance_makes_only_the_other_entities_unavailable() -> None:
    coordinator = _coordinator()
    entities = _entities(coordinator)
    assert len(entities) > 1

    # Before the first answer the stored values are shown.
    assert all(entity.available for entity in entities)

    coordinator.appliance_answers = False
    for entity in entities:
        connectivity = isinstance(entity, HomeWhizConnectivitySensor)
        assert entity.available is connectivity, entity.unique_id


@pytest.mark.parametrize("language", ["de", "en"])
def test_connectivity_sensor_has_a_name(language: str) -> None:
    # The other languages fall back to English until someone translates it.
    file = Path(__file__).parent.parent / "translations" / f"{language}.json"
    names = json.loads(file.read_text(encoding="utf-8"))["entity"]["binary_sensor"]
    assert names["appliance_connection"]["name"]


def test_bluetooth_appliance_gets_no_connectivity_sensor() -> None:
    assert _setup(Mock(spec=HomewhizBluetoothUpdateCoordinator)) == []


def test_command_is_sent_at_most_once() -> None:
    """The broker must not repeat a command that the appliance has carried out."""
    coordinator = _coordinator()
    with patch("custom_components.homewhiz.cloud.asyncio.sleep", AsyncMock()):
        coordinator._schedule_read_after_command = Mock()  # type: ignore[method-assign]
        asyncio.run(coordinator.send_command(Command(1, 2)))
    [call] = coordinator._connection.publish.call_args_list
    assert call.kwargs["qos"] == coordinator._mqtt.QoS.AT_MOST_ONCE
