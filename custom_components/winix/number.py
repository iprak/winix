"""Winix number entities (e.g. dehumidifier timer)."""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import WinixConfigEntry
from .const import ATTR_TIMER, LOGGER
from .device_wrapper import WinixDeviceWrapper
from .manager import WinixDeviceCoordinator, WinixEntity


@dataclass(frozen=True, kw_only=True)
class WinixNumberEntityDescription(NumberEntityDescription):
    """Describe a Winix number entity."""

    exists_fn: Callable[[WinixDeviceWrapper], bool]
    value_fn: Callable[[WinixDeviceWrapper], float | None]
    set_value_fn: Callable[[WinixDeviceWrapper, float], Coroutine[Any, Any, None]]


NUMBER_DESCRIPTIONS: tuple[WinixNumberEntityDescription, ...] = (
    WinixNumberEntityDescription(
        key="timer",
        translation_key="timer",
        device_class=NumberDeviceClass.DURATION,
        icon="mdi:timer-outline",
        native_min_value=0,
        native_max_value=24,
        native_step=1,
        mode=NumberMode.BOX,
        native_unit_of_measurement=UnitOfTime.HOURS,
        exists_fn=lambda device: device.is_dehumidifier,
        value_fn=lambda device: (device.get_state() or {}).get(ATTR_TIMER),
        set_value_fn=lambda device, value: device.async_set_timer(round(value)),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WinixConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Winix number entities."""
    manager = entry.runtime_data

    entities = [
        WinixNumberEntity(wrapper, manager.get_coordinator(wrapper), description)
        for description in NUMBER_DESCRIPTIONS
        for wrapper in manager.get_device_wrappers()
        if description.exists_fn(wrapper)
    ]
    async_add_entities(entities)
    LOGGER.info("Added %s number entities", len(entities))


class WinixNumberEntity(WinixEntity, NumberEntity):
    """Winix number entity (e.g. timer)."""

    entity_description: WinixNumberEntityDescription

    def __init__(
        self,
        wrapper: WinixDeviceWrapper,
        coordinator: WinixDeviceCoordinator,
        description: WinixNumberEntityDescription,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(wrapper, coordinator)
        self.entity_description = description

        self._attr_unique_id = f"{description.key.lower()}_{self._mac}"

    @property
    def native_value(self) -> float | None:
        """Return the current value."""
        return self.entity_description.value_fn(self.device_wrapper)

    async def async_set_native_value(self, value: float) -> None:
        """Set the value."""
        await self.entity_description.set_value_fn(self.device_wrapper, value)
        self.async_write_ha_state()
