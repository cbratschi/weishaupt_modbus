"""my config entry."""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from weishaupt_webif_api import WebifConnection

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF
from .kennfeld.kennfeld import PowerMap
from .modbus.coordinator import WeishauptCoordinator
from .webif.coordinator import WeishauptWebifCoordinator
from .wsb_modbus.coordinator import WeishauptCoordinator as WsbCoordinator

if TYPE_CHECKING:
    from .webif.wsb import WsbWebifCoordinator


@dataclass
class MyData:
    """My config data."""

    config_dir: str
    hass: HomeAssistant
    powermap: PowerMap | None
    mcu_lock: asyncio.Lock
    weishaupt_coordinator: WeishauptCoordinator | WsbCoordinator
    webif_api: WebifConnection | None = None
    webif_coordinator: WeishauptWebifCoordinator | None = None
    # Modbus writes are only allowed while the write-enable switch is on.
    # Enabled by default so existing installations keep working.
    write_enabled: bool = True
    wsb_coordinator: WsbWebifCoordinator | None = None


type MyConfigEntry = ConfigEntry[MyData]


def entity_identity(entry: MyConfigEntry) -> str:
    """Return the stable registry identity, independently of reconfiguration."""
    seed = entry.data.get(CONF.IDENTITY_SEED)
    if isinstance(seed, str) and seed:
        return seed
    mac = entry.data.get(CONF.MAC)
    if isinstance(mac, str) and mac and mac != "CHANGEME":
        return mac
    return f"entry_{entry.entry_id}"
