"""Number."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .configentry import MyConfigEntry
from .modbus.descriptions.all import get_entities
from .modbus.descriptions.description import NumberDescription
from .modbus.entities import WeishauptNumber
from .wsb_modbus.coordinator import WeishauptCoordinator as WsbCoordinator
from .wsb_modbus.descriptions.all import get_entities as get_wsb_entities
from .wsb_modbus.descriptions.description import (
    NumberDescription as WsbNumberDescription,
)
from .wsb_modbus.entities import WeishauptNumber as WsbNumber

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the number platform."""
    weishaupt_coordinator = config_entry.runtime_data.weishaupt_coordinator
    if isinstance(weishaupt_coordinator, WsbCoordinator):
        async_add_entities(
            [
                WsbNumber(weishaupt_coordinator, description, config_entry)
                for description in get_wsb_entities(config_entry)
                if isinstance(description, WsbNumberDescription)
            ]
        )
        return

    entities = [
        WeishauptNumber(
            weishaupt_coordinator,
            description,
            config_entry,
        )
        for description in get_entities(config_entry)
        if isinstance(description, NumberDescription)
    ]

    async_add_entities(entities)
