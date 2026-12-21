"""Model selection, upgrade behaviour and real Kennfeld files."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.weishaupt_modbus.configentry import entity_identity
from custom_components.weishaupt_modbus.const import CONF, CONST
from custom_components.weishaupt_modbus.kennfeld.kennfeld import PowerMap
from custom_components.weishaupt_modbus.profiles import (
    AUTO,
    CPU_52_R14,
    LEGACY_WSB,
    UNKNOWN,
    WSB_8,
    kennfeld_file,
)
from custom_components.weishaupt_modbus.wsb_modbus.descriptions.all import get_entities
from custom_components.weishaupt_modbus.wsb_modbus.entities import WeishauptSensor
from custom_components.weishaupt_modbus.wsb_modbus.weishaupt_modbus_client.model.device import (
    Weishaupt,
)
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType


@pytest.mark.parametrize(
    ("model", "filename", "watts"),
    [
        ("WSB 6-A-RME-AI", "weishaupt_wsb6_kennfeld.json", 5600),
        ("WSB 8-A-RME-AI", "weishaupt_wsb8_armea_kennfeld.json", 6500),
        ("WSB 12-A-RMD-AI", "weishaupt_wsb12_kennfeld.json", 9880),
        ("WSB 15-A-RMD-AI", "weishaupt_wsb15_armd_kennfeld.json", 12730),
        ("WBB 12", "weishaupt_wbb12_kennfeld.json", 9625),
        ("WBB 20", "weishaupt_wbb20_kennfeld.json", 16517),
    ],
)
async def test_automatic_map(
    hass: HomeAssistant, model: str, filename: str, watts: int
) -> None:
    """Check the bundled map's reference point at A0/W35."""
    data = {CONF.MODEL: model, CONF.KENNFELD_FILE: AUTO}
    assert kennfeld_file(data) == filename
    power = PowerMap(MagicMock(data=data), hass)
    await power.initialize()
    assert power.map(0, 350) == watts


async def test_manual_map_and_device_details(hass: HomeAssistant) -> None:
    """Observe the saved WSB 8 choice, override it, and switch back to automatic."""
    data = {
        CONF.MAC: "example",
        CONF.MODEL: WSB_8,
        CONF.FIRMWARE: CPU_52_R14,
        CONF.KENNFELD_FILE: "weishaupt_wsb8_kennfeld.json",
    }
    entry = MagicMock(data=data)
    power = PowerMap(entry, hass)
    await power.initialize()
    assert power.map(0, 350) == 6450
    data[CONF.KENNFELD_FILE] = AUTO
    await power.initialize()
    assert power.map(0, 350) == 6500
    entry.runtime_data = SimpleNamespace(powermap=power, wsb_coordinator=None)
    description = next(e for e in get_entities(entry) if e.key == "thermal_power")
    sensor = WeishauptSensor(MagicMock(), description, entry)
    assert sensor.device_info.model == WSB_8
    assert sensor.device_info.sw_version == CPU_52_R14
    assert (sensor.extra_state_attributes or {})[
        "kennfeld_file"
    ] == "weishaupt_wsb8_armea_kennfeld.json"
    entry.runtime_data.wsb_coordinator = MagicMock(
        controller_firmware="WWP-CPU COM V5.2 R15"
    )
    assert sensor.device_info.sw_version == "WWP-CPU COM V5.2 R15"
    assert sensor.unique_id == "example_heat_pump_thermal_power"


@pytest.mark.parametrize(
    "model", [UNKNOWN, "WSB 8-B", "WSB 10-A-RME-AI", "WSB 18-A-RMD-AI"]
)
async def test_unmatched_model(hass: HomeAssistant, model: str) -> None:
    """Keep raw measurements and controller COP independent of the curve."""
    entry = MagicMock(data={CONF.MODEL: model, CONF.MAC: "example"})
    power = PowerMap(entry, hass)
    await power.initialize()
    assert kennfeld_file(entry.data) is None
    assert power.map(0, 350) is None
    entry.runtime_data = SimpleNamespace(powermap=power, wsb_coordinator=None)
    coordinator = MagicMock(
        last_update_success=True,
        data=SimpleNamespace(updated={"heat_pump", "system", "statistics"}),
        device=SimpleNamespace(
            heat_pump_input=SimpleNamespace(flow_temperature=350, power_request=60),
            system_input=SimpleNamespace(intake_temperature=0),
            statistics_input=SimpleNamespace(monthly_cop=3.45),
        ),
    )
    sensors = {
        item.key: WeishauptSensor(coordinator, item, entry)
        for item in get_entities(entry)
        if (item.report_name, item.key)
        in {
            ("heat_pump", "thermal_power"),
            ("statistics", "monthly_cop"),
            ("heat_pump", "flow_temperature"),
        }
    }
    assert not sensors["thermal_power"].available
    assert sensors["thermal_power"].native_value is None
    assert sensors["monthly_cop"].native_value == 3.45
    assert sensors["flow_temperature"].available
    assert sensors["flow_temperature"].native_value == 350


async def test_configure_and_change_model(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Auto follows a model change while the config entry keeps its identity."""
    flow = hass.config_entries.flow
    host = "heatpump.example"
    with (
        patch(
            "custom_components.weishaupt_modbus.config_flow.check_modbus_connection",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.async_setup_entry", return_value=True
        ),
    ):
        form = await flow.async_init(CONST.DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(
            form["flow_id"],
            {
                CONF.HOST: host,
                CONF.MAC: "02:00:00:00:00:01",
                CONF.MODEL: WSB_8,
                CONF.FIRMWARE: " V5.2 Rev. 14 ",
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
        identity = entity_identity(entry)
        assert entry.data[CONF.FIRMWARE] == CPU_52_R14
        assert entry.data[CONF.WSB_READ_ONLY]
        assert entry.data[CONF.KENNFELD_FILE] == AUTO
        assert kennfeld_file(entry.data) == "weishaupt_wsb8_armea_kennfeld.json"
        form = await flow.async_init(
            CONST.DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        result = await flow.async_configure(
            form["flow_id"],
            {CONF.HOST: host, CONF.MODEL: "WBB 20", CONF.FIRMWARE: "V5.3"},
        )
        assert result["reason"] == "reconfigure_successful"
        assert entity_identity(entry) == identity
        assert not entry.data[CONF.WSB_READ_ONLY]
        assert entry.data[CONF.FIRMWARE] == "V5.3"
        assert kennfeld_file(entry.data) == "weishaupt_wbb20_kennfeld.json"


async def test_reconfigure_existing_wsb(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Use observed firmware and retain a missing manual file and old identity."""
    flow = hass.config_entries.flow
    host = "heatpump.example"
    with (
        patch(
            "custom_components.weishaupt_modbus.config_flow.check_modbus_connection",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.async_setup_entry", return_value=True
        ),
    ):
        form = await flow.async_init(CONST.DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(
            form["flow_id"], {CONF.HOST: host, CONF.MAC: "02:00:00:00:00:02"}
        )
        entry = result["result"]
        hass.config_entries.async_update_entry(
            entry,
            data={
                CONF.HOST: host,
                CONF.WSB_READ_ONLY: True,
                CONF.CB_WEBIF: True,
                CONF.IDENTITY_SEED: "original",
                CONF.UID_MIGRATION: True,
                CONF.KENNFELD_FILE: "custom_kennfeld.json",
            },
        )
        entry.runtime_data = SimpleNamespace(
            wsb_coordinator=SimpleNamespace(controller_firmware=CPU_52_R14)
        )
        form = await flow.async_init(
            CONST.DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        assert form["data_schema"] is not None
        defaults = form["data_schema"]({CONF.HOST: host})
        assert defaults[CONF.MODEL] == LEGACY_WSB
        assert defaults[CONF.FIRMWARE] == CPU_52_R14
        assert defaults[CONF.KENNFELD_FILE] == "custom_kennfeld.json"
        initial = {(type(e), e.report_name, e.key) for e in get_entities(entry)}
        next_form = await flow.async_configure(
            form["flow_id"], {CONF.HOST: host, CONF.MODEL: WSB_8}
        )
        assert next_form["step_id"] == "webif"
        result = await flow.async_configure(next_form["flow_id"], {})
        assert result["reason"] == "reconfigure_successful"
        assert kennfeld_file(entry.data) == "custom_kennfeld.json"
        assert entity_identity(entry) == "original"
        assert entry.data[CONF.UID_MIGRATION]
        assert {(type(e), e.report_name, e.key) for e in get_entities(entry)} == initial


@pytest.mark.parametrize("firmware", [UNKNOWN, "WWP-CPU COM V5.2 R15", "V5.3"])
def test_unverified_firmware(firmware: str) -> None:
    """Suppress all three unverified setpoints and preserve other WSB entities."""
    data = {CONF.MODEL: WSB_8, CONF.FIRMWARE: firmware}
    legacy = get_entities(MagicMock(data={CONF.WSB_READ_ONLY: True}))
    expected = {
        (item.report_name, item.key)
        for item in legacy
        if getattr(item, "update_report", None) != "wsb_pump_settings"
    }
    current = get_entities(MagicMock(data=data))
    assert {(item.report_name, item.key) for item in current} == expected


@pytest.mark.parametrize(
    "contents", [None, "{", "[]", '{"compiled_grid":{"0":["oops",5]}}']
)
async def test_manual_file_failure(hass: HomeAssistant, contents: str | None) -> None:
    """Never substitute an automatic map for a missing or invalid manual choice."""
    folder = Path(hass.config.path("custom_components", CONST.DOMAIN, "kennfeld"))
    await hass.async_add_executor_job(folder.mkdir, 0o755, True)
    manual = "custom_kennfeld.json"
    if contents is not None:
        await hass.async_add_executor_job(
            (folder / manual).write_text, contents, "utf-8"
        )
    data = {CONF.MODEL: WSB_8, CONF.KENNFELD_FILE: manual}
    power = PowerMap(MagicMock(data=data), hass)
    await power.initialize()
    assert power.map(0, 350) is None


async def test_estimate_from_raw_registers(hass: HomeAssistant) -> None:
    """Check raw tenths through the Modbus decoder, WSB 8 map and HA sensor."""

    class Controller:
        async def read_input_registers(self, address: int, count: int) -> list[int]:
            values = {30002: 70, 33103: 16, 33104: 370}
            return [values.get(i, 0) for i in range(address, address + count)]

    data = {CONF.MAC: "example", CONF.MODEL: WSB_8, CONF.KENNFELD_FILE: AUTO}
    entry = MagicMock(data=data)
    power = PowerMap(entry, hass)
    await power.initialize()
    entry.runtime_data = SimpleNamespace(powermap=power, wsb_coordinator=None)
    device = Weishaupt(Controller(), ["system", "heat_pump"], wsb_read_only=True)
    report = await device.async_update()
    assert not report.failed
    coordinator = MagicMock(device=device, data=report, last_update_success=True)
    desc = next(e for e in get_entities(entry) if e.key == "thermal_power")
    sensor = WeishauptSensor(coordinator, desc, entry)
    assert device.system_input.intake_temperature == 7
    assert device.heat_pump_input.flow_temperature == 37
    assert sensor.available
    assert sensor.native_value == pytest.approx(1257.5568)
    coordinator.data = SimpleNamespace(updated={"heat_pump"})
    assert not sensor.available
