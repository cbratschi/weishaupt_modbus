"""Setting up sensor entities."""

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .configentry import MyConfigEntry
from .modbus.descriptions.all import get_entities
from .modbus.descriptions.description import SensorDescription
from .modbus.entities import WeishauptSensor
from .webif.description.all import get_webif_entities
from .webif.description.description import WebifSensorDescription
from .webif.entity import WebifSensor
from .webif.wsb import WSB_FIELDS, WsbWebifOverview, WsbWebifSensor
from .wsb_modbus.coordinator import WeishauptCoordinator as WsbCoordinator
from .wsb_modbus.descriptions.all import get_entities as get_wsb_entities
from .wsb_modbus.descriptions.description import (
    SensorDescription as WsbSensorDescription,
)
from .wsb_modbus.entities import WeishauptSensor as WsbSensor

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    weishaupt_coordinator = config_entry.runtime_data.weishaupt_coordinator
    if isinstance(weishaupt_coordinator, WsbCoordinator):
        async_add_entities(
            [
                WsbSensor(weishaupt_coordinator, description, config_entry)
                for description in get_wsb_entities(config_entry)
                if isinstance(description, WsbSensorDescription)
            ]
        )
        if wsb_coordinator := config_entry.runtime_data.wsb_coordinator:
            overview = WsbWebifOverview(config_entry)
            async_add_entities([overview])
            async_add_entities(
                WsbWebifSensor(wsb_coordinator, config_entry, field, overview)
                for field in WSB_FIELDS
            )
        return

    entities: list[WeishauptSensor | WebifSensor] = [
        WeishauptSensor(
            weishaupt_coordinator,
            description,
            config_entry,
        )
        for description in get_entities(config_entry)
        if isinstance(description, SensorDescription)
    ]

    webif_coordinator = config_entry.runtime_data.webif_coordinator
    if webif_coordinator is not None:  # pragma: no cover
        entities.extend(
            WebifSensor(
                webif_coordinator,
                description,
                config_entry,
            )
            for description in get_webif_entities(config_entry)
            if isinstance(description, WebifSensorDescription)
        )

    async_add_entities(entities)
