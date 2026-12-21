"""Exercise the RC04 switch against a queued WSB write."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.weishaupt_modbus.const import CONF, CONST
from custom_components.weishaupt_modbus.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.weishaupt_modbus.modbus.coordinator import scan_interval
from custom_components.weishaupt_modbus.profiles import WSB_8, kennfeld_file
from custom_components.weishaupt_modbus.switch import WeishauptWriteEnableSwitch
from custom_components.weishaupt_modbus.wsb_modbus.coordinator import (
    WeishauptCoordinator,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError


async def test_wsb_switch_during_poll(hass: HomeAssistant) -> None:
    """A write waiting behind a poll must observe the current switch state."""
    entry = MagicMock()
    entry.entry_id = "synthetic"
    entry.data = {
        CONF.MODEL: WSB_8,
        CONF.FIRMWARE: "V5.2 Rev. 14",
        CONF.IDENTITY_SEED: "stable",
    }
    entry.options = {CONST.OPTION_SCAN_INTERVAL: 30}
    entry.runtime_data.write_enabled = True
    entry.runtime_data.webif_api = None
    entry.runtime_data.webif_coordinator = None
    entry.runtime_data.wsb_coordinator = None
    device = MagicMock()
    setter = AsyncMock()
    lock = asyncio.Lock()
    coordinator = WeishauptCoordinator(
        hass, device, lock, config_entry=entry, update_interval=scan_interval(entry)
    )
    entry.runtime_data.weishaupt_coordinator = coordinator
    assert coordinator.update_interval == timedelta(seconds=30)
    switch = WeishauptWriteEnableSwitch(entry)
    assert switch.unique_id == "stable_system_modbus_write_enabled"
    async with lock:
        write = asyncio.create_task(coordinator.async_write_setting(setter, 21.5))
        await asyncio.sleep(0)
        assert not write.done()
        with patch.object(switch, "async_write_ha_state"):
            await switch.async_turn_off()
    with pytest.raises(ServiceValidationError, match="write_disabled"):
        await write
    setter.assert_not_awaited()
    device.async_update.assert_not_called()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["config_entry"][CONF.IDENTITY_SEED] == "**REDACTED**"
    assert diagnostics["write_enabled"] is False
    assert diagnostics["profile"]["pump_layout"] == "WSB_43103"
    assert not diagnostics["webif"]["enabled"]


def test_legacy_wab8_filename() -> None:
    """Preserve the manual selection of the map renamed in RC04."""
    data = {CONF.KENNFELD_FILE: "weishaupt._wab8_kennfeld.json"}
    assert kennfeld_file(data) == "weishaupt_wab8_kennfeld.json"
