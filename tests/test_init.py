"""Tests for integration initialization."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.weishaupt_modbus import (
    PLATFORMS,
    async_migrate_entry,
    async_setup_entry,
    async_unload_entry,
    update_listener,
)
from custom_components.weishaupt_modbus.const import CONF
from custom_components.weishaupt_modbus.profiles import CPU_52_R14, WSB_8


@pytest.mark.asyncio
async def test_update_listener():
    """Test that the config entry is reloaded."""
    hass = MagicMock()
    hass.config_entries.async_reload = AsyncMock()

    entry = MagicMock()
    entry.entry_id = "test_entry"

    await update_listener(hass, entry)

    hass.config_entries.async_reload.assert_awaited_once_with("test_entry")


@pytest.mark.asyncio
async def test_async_unload_entry_without_webif():
    """Test unloading without WebIF."""
    hass = MagicMock()
    entry = MagicMock()
    entry.runtime_data.webif_api = None
    entry.runtime_data.wsb_coordinator = None
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    result = await async_unload_entry(hass, entry)

    assert result is True
    hass.config_entries.async_unload_platforms.assert_awaited_once_with(
        entry,
        PLATFORMS,
    )


@pytest.mark.asyncio
async def test_async_unload_entry_with_webif():
    """Test unloading with WebIF."""
    hass = MagicMock()
    entry = MagicMock()

    webif_api = MagicMock()
    webif_api.close = AsyncMock()
    entry.runtime_data.webif_api = webif_api
    entry.runtime_data.wsb_coordinator = None

    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    result = await async_unload_entry(hass, entry)

    assert result is True
    webif_api.close.assert_awaited_once()
    hass.config_entries.async_unload_platforms.assert_awaited_once_with(
        entry,
        PLATFORMS,
    )


@pytest.mark.asyncio
async def test_async_migrate_entry_from_version_1():
    """Test migration of an old version 1 entry."""
    legacy_const = SimpleNamespace(
        DEF_PREFIX="weishaupt_wbb",
    )

    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.version = 1
    config_entry.entry_id = "test_entry"
    config_entry.data = {
        CONF.HOST: "192.168.1.100",
    }

    with patch(
        "custom_components.weishaupt_modbus.CONST",
        legacy_const,
    ):
        result = await async_migrate_entry(hass, config_entry)

    assert result is True

    final_call = hass.config_entries.async_update_entry.call_args_list[-1]
    data = final_call.kwargs["data"]

    # Version 1 -> 2
    assert data[CONF.PREFIX] == "weishaupt_wbb"
    assert data[CONF.DEVICE_POSTFIX] == ""
    assert CONF.KENNFELD_FILE not in data

    # Version 2 -> 3
    assert data[CONF.HK2] is False
    assert data[CONF.HK3] is False
    assert data[CONF.HK4] is False
    assert data[CONF.HK5] is False

    # Version 3 -> 4
    assert data[CONF.NAME_DEVICE_PREFIX] is False
    assert data[CONF.NAME_TOPIC_PREFIX] is False

    # Version 4 -> 5
    assert data[CONF.CB_WEBIF] is False
    assert data[CONF.USERNAME] == ""
    assert data[CONF.PASSWORD] == ""
    assert data[CONF.WEBIF_TOKEN] == ""

    # Version 7 -> 8
    assert data[CONF.CB_WEBIF_MOCKUP_DATA] is False
    assert data[CONF.CB_WEBIF_HK1] is False
    assert data[CONF.CB_WEBIF_HK2] is False
    assert data[CONF.CB_WEBIF_HK3] is False
    assert data[CONF.CB_WEBIF_HK4] is False
    assert data[CONF.CB_WEBIF_HK5] is False
    assert data[CONF.CB_WEBIF_WP] is False
    assert data[CONF.CB_WEBIF_2WEZ] is False
    assert data[CONF.CB_WEBIF_SATISTICS] is False

    # Version 8 -> 9
    assert CONF.MAC not in data
    assert data[CONF.IDENTITY_SEED] == "entry_test_entry"

    # Final migration version
    assert final_call.kwargs["version"] == 9
    assert final_call.kwargs["minor_version"] == 1


@pytest.mark.asyncio
async def test_async_migrate_entry_to_version_9():
    """Test migration of an entry at version 8."""
    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.version = 8
    config_entry.data = {
        CONF.HOST: "192.168.1.100",
        CONF.MAC: "02:00:00:00:00:01",
    }

    result = await async_migrate_entry(hass, config_entry)

    assert result is True

    update_calls = hass.config_entries.async_update_entry.call_args_list

    assert len(update_calls) == 1
    assert update_calls[0].kwargs["version"] == 9
    assert update_calls[0].kwargs["minor_version"] == 1
    assert update_calls[0].kwargs["data"][CONF.MAC] == "02:00:00:00:00:01"
    assert update_calls[0].kwargs["data"][CONF.IDENTITY_SEED] == "02:00:00:00:00:01"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selection", "wsb_profile", "pump_settings"),
    [
        ({CONF.WSB_READ_ONLY: False}, False, False),
        ({CONF.WSB_READ_ONLY: True}, True, True),
        ({CONF.MODEL: "WBB 12", CONF.WSB_READ_ONLY: True}, False, False),
        ({CONF.MODEL: WSB_8}, True, False),
        ({CONF.MODEL: WSB_8, CONF.FIRMWARE: CPU_52_R14}, True, True),
        ({CONF.MODEL: "WSB 12-A-RMD-AI", CONF.FIRMWARE: CPU_52_R14}, True, False),
    ],
)
async def test_async_setup_entry_without_webif(
    selection: dict, wsb_profile: bool, pump_settings: bool
) -> None:
    """Test setting up the integration without WebIF."""
    hass = MagicMock()
    hass.config.config_dir = "/config"
    hass.states.async_all.return_value = []

    entry = MagicMock()
    entry.data = {
        CONF.HOST: "192.168.1.100",
        CONF.PORT: 502,
        CONF.MAC: "AA:BB:CC:DD:EE:FF",
        CONF.UID_MIGRATION: True,
        CONF.CB_WEBIF: False,
        **selection,
        CONF.HK2: True,
        CONF.HK3: True,
        CONF.HK4: True,
        CONF.HK5: True,
    }

    entry.runtime_data = None
    entry.add_update_listener = MagicMock()
    entry.async_on_unload = MagicMock()

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()

    powermap = MagicMock()
    powermap.initialize = AsyncMock()

    with (
        patch("custom_components.weishaupt_modbus.WebifConnection") as webif,
        patch("custom_components.weishaupt_modbus.dr.async_entries_for_config_entry", return_value=[]),
        patch(
            "custom_components.weishaupt_modbus.async_get_unit",
            return_value=MagicMock(),
        ) as mock_get_unit,
        patch(
            "custom_components.weishaupt_modbus.Weishaupt",
            return_value=MagicMock(),
        ) as mock_weishaupt,
        patch(
            "custom_components.weishaupt_modbus.WeishauptCoordinator",
            return_value=coordinator,
        ) as mock_coordinator,
        patch(
            "custom_components.weishaupt_modbus.PowerMap",
            return_value=powermap,
        ) as mock_powermap,
        patch(
            "custom_components.weishaupt_modbus.asyncio.Lock",
            return_value=MagicMock(),
        ),
    ):
        hass.config_entries.async_forward_entry_setups = AsyncMock()

        result = await async_setup_entry(hass, entry)

    assert result is True
    webif.assert_not_called()
    assert entry.runtime_data.webif_api is None
    assert entry.runtime_data.webif_coordinator is None
    assert entry.runtime_data.wsb_coordinator is None
    hass.config_entries.async_update_entry.assert_not_called()

    mock_get_unit.assert_called_once()
    mock_weishaupt.assert_called_once()
    mock_coordinator.assert_called_once()
    coordinator.async_config_entry_first_refresh.assert_awaited_once()

    mock_powermap.assert_called_once_with(entry, hass)
    powermap.initialize.assert_awaited_once()

    assert entry.runtime_data.powermap is powermap

    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
        entry,
        PLATFORMS,
    )

    assert mock_weishaupt.call_args.kwargs["wsb_read_only"] is wsb_profile
    reports = [
        "system",
        "heat_pump",
        "heating_circuit",
        "domestic_hot_water",
        "second_heat_source",
        "statistics",
        "io",
        "heating_circuit2",
        "heating_circuit3",
        "heating_circuit4",
        "heating_circuit5",
    ]
    if wsb_profile:
        reports.extend(
            [
                "wsb_system_settings",
                "wsb_heating_circuit_settings",
                "wsb_hot_water_settings",
            ]
        )
    if pump_settings:
        reports.append("wsb_pump_settings")
    assert mock_weishaupt.call_args.args[1] == reports


@pytest.mark.asyncio
async def test_async_setup_entry_runs_uid_migration() -> None:
    """Test entity UID migration during setup."""
    hass = MagicMock()
    hass.config.config_dir = "/config"
    hass.states.async_all.return_value = []

    entry = MagicMock()
    entry.data = {
        CONF.HOST: "192.168.1.100",
        CONF.PORT: 502,
        CONF.MAC: "AA:BB:CC:DD:EE:FF",
        CONF.UID_MIGRATION: False,
        CONF.CB_WEBIF: False,
    }

    entry.runtime_data = None
    entry.add_update_listener = MagicMock()
    entry.async_on_unload = MagicMock()

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()

    powermap = MagicMock()
    powermap.initialize = AsyncMock()

    with (
        patch(
            "custom_components.weishaupt_modbus.migrate_entities",
        ) as mock_migrate,
        patch(
            "custom_components.weishaupt_modbus.async_get_unit",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.Weishaupt",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.WeishauptCoordinator",
            return_value=coordinator,
        ),
        patch(
            "custom_components.weishaupt_modbus.PowerMap",
            return_value=powermap,
        ),
    ):
        hass.config_entries.async_forward_entry_setups = AsyncMock()

        result = await async_setup_entry(hass, entry)

    assert result is True

    mock_migrate.assert_called_once_with(entry, hass)

    update_call = hass.config_entries.async_update_entry.call_args
    assert update_call.kwargs["data"][CONF.UID_MIGRATION] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("wsb_profile", [False, True])
async def test_async_setup_entry_with_webif(wsb_profile: bool) -> None:
    """Test setting up the integration with WebIF enabled."""
    hass = MagicMock()
    hass.config.config_dir = "/config"
    hass.states.async_all.return_value = []

    entry = MagicMock()
    entry.data = {
        CONF.HOST: "192.168.1.100",
        CONF.PORT: 502,
        CONF.MAC: "AA:BB:CC:DD:EE:FF",
        CONF.UID_MIGRATION: True,
        CONF.CB_WEBIF: True,
        CONF.WSB_READ_ONLY: wsb_profile,
        CONF.USERNAME: "admin",
        CONF.PASSWORD: "secret",
    }

    entry.runtime_data = None
    entry.add_update_listener = MagicMock()
    entry.async_on_unload = MagicMock()

    webif_api = MagicMock()

    webif_coordinator = MagicMock()
    webif_coordinator.async_refresh = AsyncMock()
    wsb_coordinator = MagicMock()
    wsb_coordinator.async_refresh = AsyncMock()
    tasks = []

    def start_background(_hass, coroutine, _name):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    entry.async_create_background_task = start_background

    modbus_coordinator = MagicMock()
    modbus_coordinator.async_config_entry_first_refresh = AsyncMock()

    powermap = MagicMock()
    powermap.initialize = AsyncMock()

    with (
        patch(
            "custom_components.weishaupt_modbus."
            + ("WsbWebifConnection" if wsb_profile else "WebifConnection"),
            return_value=webif_api,
        ) as mock_webif,
        patch(
            "custom_components.weishaupt_modbus.WeishauptWebifCoordinator",
            return_value=webif_coordinator,
        ) as mock_webif_coordinator,
        patch(
            "custom_components.weishaupt_modbus.WsbWebifCoordinator",
            return_value=wsb_coordinator,
        ) as mock_wsb_coordinator,
        patch(
            "custom_components.weishaupt_modbus.dr.async_entries_for_config_entry",
            return_value=[],
        ),
        patch(
            "custom_components.weishaupt_modbus.async_get_unit",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.Weishaupt",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.WeishauptCoordinator",
            return_value=modbus_coordinator,
        ),
        patch(
            "custom_components.weishaupt_modbus.PowerMap",
            return_value=powermap,
        ),
    ):
        hass.config_entries.async_forward_entry_setups = AsyncMock()

        result = await async_setup_entry(hass, entry)

    assert result is True

    webif_options = {"request_delay": 1.0} if wsb_profile else {}
    webif_options.update(normalized=True, wait_on_cooldown=False)
    mock_webif.assert_called_once_with(
        ip="192.168.1.100",
        user="admin",
        password="secret",
        **webif_options,
    )

    modbus_coordinator.async_config_entry_first_refresh.assert_awaited_once()
    assert entry.runtime_data.webif_api is webif_api
    if wsb_profile:
        mock_webif_coordinator.assert_not_called()
        mock_wsb_coordinator.assert_called_once()
        wsb_coordinator.async_refresh.assert_not_awaited()
        assert len(tasks) == 1
        await tasks[0]
        wsb_coordinator.async_refresh.assert_awaited_once()
        assert entry.runtime_data.wsb_coordinator is wsb_coordinator
        assert entry.runtime_data.webif_coordinator is None
    else:
        mock_wsb_coordinator.assert_not_called()
        mock_webif_coordinator.assert_called_once()
        webif_coordinator.async_refresh.assert_awaited_once()
        assert entry.runtime_data.wsb_coordinator is None
        assert entry.runtime_data.webif_coordinator is webif_coordinator


@pytest.mark.asyncio
async def test_async_setup_entry_logs_invalid_sensor_unit(caplog) -> None:
    """Test that invalid global sensor units are logged."""
    hass = MagicMock()
    hass.config.config_dir = "/config"

    invalid_state = MagicMock()
    invalid_state.entity_id = "sensor.invalid"
    invalid_state.attributes = {
        "unit_of_measurement": 123,
    }
    hass.states.async_all.return_value = [invalid_state]

    entry = MagicMock()
    entry.data = {
        CONF.HOST: "192.168.1.100",
        CONF.PORT: 502,
        CONF.MAC: "AA:BB:CC:DD:EE:FF",
        CONF.UID_MIGRATION: True,
        CONF.CB_WEBIF: False,
    }

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()

    powermap = MagicMock()
    powermap.initialize = AsyncMock()

    with (
        patch(
            "custom_components.weishaupt_modbus.async_get_unit",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.Weishaupt",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.weishaupt_modbus.WeishauptCoordinator",
            return_value=coordinator,
        ),
        patch(
            "custom_components.weishaupt_modbus.PowerMap",
            return_value=powermap,
        ),
    ):
        hass.config_entries.async_forward_entry_setups = AsyncMock()

        result = await async_setup_entry(hass, entry)

    assert result is True
    assert "INVALID GLOBAL SENSOR UNIT" in caplog.text
