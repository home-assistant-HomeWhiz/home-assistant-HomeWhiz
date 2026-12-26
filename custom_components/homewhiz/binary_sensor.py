import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from custom_components.homewhiz import DOMAIN
from custom_components.homewhiz.appliance_controls import (
    BooleanControl,
    WriteBooleanControl,
    generate_controls_from_config,
)
from custom_components.homewhiz.cloud import HomewhizCloudUpdateCoordinator
from custom_components.homewhiz.config_flow import EntryData
from custom_components.homewhiz.entity import HomeWhizEntity, build_device_info
from custom_components.homewhiz.helper import build_entry_data
from custom_components.homewhiz.homewhiz import HomewhizCoordinator, is_refrigerator

_LOGGER: logging.Logger = logging.getLogger(__package__)

FRIDGE_DOOR_INDEX = 57


class HomeWhizBinarySensorEntity(HomeWhizEntity, BinarySensorEntity):
    def __init__(
        self,
        coordinator: HomewhizCoordinator,
        control: BooleanControl,
        device_name: str,
        data: EntryData,
    ):
        super().__init__(coordinator, device_name, control.key, data)
        self._control = control

    @property
    def is_on(self) -> bool | None:  # type: ignore[override]
        if self.coordinator.data is None:
            return None
        return self._control.get_value(self.coordinator.data)


class HomeWhizConnectivitySensor(
    CoordinatorEntity[HomewhizCloudUpdateCoordinator],  # type: ignore[type-arg]
    BinarySensorEntity,
):
    """Whether the appliance itself answers, not only the cloud.

    The other entities are unavailable while it is off. The states come from the
    device class, so Home Assistant translates them.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "appliance_connection"

    def __init__(
        self,
        coordinator: HomewhizCloudUpdateCoordinator,
        device_name: str,
        data: EntryData,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{device_name}_appliance_connection"
        self._attr_device_info = build_device_info(device_name, data)

    @property
    def available(self) -> bool:  # type: ignore[override]
        return self.coordinator.is_cloud_connected

    @property
    def is_on(self) -> bool | None:  # type: ignore[override]
        return self.coordinator.appliance_answers


class FridgeDoorSensor(HomeWhizEntity, BinarySensorEntity):
    """Live state of the fridge door: 0 is open, 1 is closed.

    The config does not describe this byte, and an appliance that does not use
    it probably always sends 0. The state therefore stays unknown until the
    door was seen closed once, instead of being reported as open forever.
    """

    def __init__(
        self,
        coordinator: HomewhizCloudUpdateCoordinator,
        device_name: str,
        data: EntryData,
    ):
        super().__init__(coordinator, device_name, "fridge_door", data)
        self._attr_device_class = BinarySensorDeviceClass.DOOR
        self._seen_closed = False

    @property
    def is_on(self) -> bool | None:  # type: ignore[override]
        data = self.coordinator.data
        if (
            data is None
            or len(data) <= FRIDGE_DOOR_INDEX
            or data[FRIDGE_DOOR_INDEX] not in {0, 1}
        ):
            return None
        if data[FRIDGE_DOOR_INDEX] == 1:
            self._seen_closed = True
            return False
        return True if self._seen_closed else None


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    data = build_entry_data(entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    controls = generate_controls_from_config(entry.entry_id, data.contents.config)
    boolean_controls = [
        c
        for c in controls
        if isinstance(c, BooleanControl) and not isinstance(c, WriteBooleanControl)
    ]
    _LOGGER.debug("Binary sensors: %s", [c.key for c in boolean_controls])
    entities: list[BinarySensorEntity] = [
        HomeWhizBinarySensorEntity(coordinator, control, entry.title, data)
        for control in boolean_controls
    ]
    if isinstance(coordinator, HomewhizCloudUpdateCoordinator):
        entities.append(HomeWhizConnectivitySensor(coordinator, entry.title, data))
        if is_refrigerator(entry.data.get("appliance_info")):
            entities.append(FridgeDoorSensor(coordinator, entry.title, data))
    async_add_entities(entities)
