import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from custom_components.homewhiz.binary_sensor import FridgeDoorSensor
from custom_components.homewhiz.homewhiz import is_refrigerator


def _data(door: int | None) -> bytearray:
    return bytearray([0] * 57 + ([] if door is None else [door]))


def _sensor(data: bytearray | None) -> FridgeDoorSensor:
    entry_data = Mock(appliance_info=None)
    return FridgeDoorSensor(Mock(data=data), "fridge", entry_data)


def test_door_follows_the_byte_once_it_was_closed() -> None:
    sensor = _sensor(_data(1))
    assert sensor.is_on is False
    sensor.coordinator.data = _data(0)
    assert sensor.is_on is True


@pytest.mark.parametrize("data", [None, _data(None), _data(0), _data(9)])
def test_door_is_unknown_when_the_byte_is_not_in_use(data: bytearray | None) -> None:
    assert _sensor(data).is_on is None


@pytest.mark.parametrize("language", ["en", "de", "pl"])
def test_door_has_a_name(language: str) -> None:
    file = Path(__file__).parents[1] / "translations" / f"{language}.json"
    names = json.loads(file.read_text(encoding="utf-8"))["entity"]
    assert names["binary_sensor"]["fridge_door"]["name"]


def test_is_refrigerator() -> None:
    assert is_refrigerator({"applianceType": 2})
    assert not is_refrigerator({"applianceType": 7})
    assert not is_refrigerator(None)
