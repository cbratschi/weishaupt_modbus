"""Diagnostics support for Weishaupt Modbus."""

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.redact import async_redact_data

from .configentry import MyData
from .const import CONF
from .profiles import kennfeld_file, pump_layout, use_wsb_profile

TO_REDACT = {
    CONF.IDENTITY_SEED,
    CONF.HOST,
    CONF.MAC,
    CONF.PASSWORD,
    CONF.USERNAME,
    CONF.WEBIF_TOKEN,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry[MyData],
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime_data = entry.runtime_data
    coordinator = runtime_data.weishaupt_coordinator

    wsb = use_wsb_profile(entry.data)
    wsb_webif = runtime_data.wsb_coordinator if wsb else None
    report = coordinator.data
    fields = {}
    if wsb:
        fields = {
            "wsb_last_update_success": wsb_webif.last_update_success
            if wsb_webif
            else None,
            "wsb_available_fields": sorted(wsb_webif.data or {})
            if wsb_webif and wsb_webif.last_update_success
            else [],
        }

    return {
        "config_entry": async_redact_data(entry.data, TO_REDACT),
        "options": dict(entry.options),
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "data": {
                "updated": sorted(report.updated)
                if report is not None and coordinator.last_update_success
                else [],
                "failed": {
                    name: type(error).__name__ for name, error in report.failed.items()
                }
                if report is not None
                else {},
            },
        },
        "profile": {
            "pump_layout": pump_layout(entry.data).name,
            "kennfeld_file": kennfeld_file(entry.data),
        },
        "write_enabled": runtime_data.write_enabled,
        "webif": {
            "enabled": runtime_data.webif_api is not None,
            "coordinator_available": runtime_data.webif_coordinator is not None
            or wsb_webif is not None,
            **fields,
        },
    }
