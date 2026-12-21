"""Select."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .configentry import MyConfigEntry
from .modbus.descriptions.all import get_entities
from .modbus.descriptions.description import SelectDescription
from .modbus.entities import WeishauptSelect
from .wsb_modbus.coordinator import WeishauptCoordinator as WsbCoordinator
from .wsb_modbus.descriptions.all import get_entities as get_wsb_entities
from .wsb_modbus.descriptions.description import (
    SelectDescription as WsbSelectDescription,
)
from .wsb_modbus.entities import WeishauptSelect as WsbSelect

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the select platform."""
    weishaupt_coordinator = config_entry.runtime_data.weishaupt_coordinator
    if isinstance(weishaupt_coordinator, WsbCoordinator):
        async_add_entities(
            [
                WsbSelect(weishaupt_coordinator, description, config_entry)
                for description in get_wsb_entities(config_entry)
                if isinstance(description, WsbSelectDescription)
            ]
        )
        return

    entities = [
        WeishauptSelect(
            weishaupt_coordinator,
            description,
            config_entry,
        )
        for description in get_entities(config_entry)
        if isinstance(description, SelectDescription)
    ]

    async_add_entities(entities)
