"""Daily Modbus snapshots, including delayed midnight rollover."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.weishaupt_modbus.const import CONF
from custom_components.weishaupt_modbus.wsb_modbus.coordinator import (
    WeishauptCoordinator,
)
from custom_components.weishaupt_modbus.wsb_modbus.descriptions.description import (
    SensorDescription,
)
from custom_components.weishaupt_modbus.wsb_modbus.descriptions.params import ENERGY
from custom_components.weishaupt_modbus.wsb_modbus.descriptions.stats import (
    DAILY_SNAPSHOTS,
    STATISTICS_ENTITIES,
)
from custom_components.weishaupt_modbus.wsb_modbus.entities import WeishauptSensor
from homeassistant.components.sensor import SensorStateClass, recorder
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

ZONE = ZoneInfo("Europe/Zurich")


@pytest.mark.parametrize(("month", "day", "hours"), [(3, 29, 23), (10, 25, 25)])
async def test_daily_snapshots(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    month: int,
    day: int,
    hours: int,
) -> None:
    """Anchor resets to a valid local report, independent of value changes."""
    midnight = datetime(2026, month, day, tzinfo=ZONE)
    now = midnight + timedelta(seconds=15)
    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZONE)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    entry = MagicMock(data={CONF.MAC: "example"})
    stats = SimpleNamespace()
    success = SimpleNamespace(updated={"statistics"}, failed={})
    device = MagicMock(
        async_update=AsyncMock(return_value=success), statistics_input=stats
    )

    def create() -> tuple[WeishauptCoordinator, list[WeishauptSensor]]:
        coord = WeishauptCoordinator(hass, device, asyncio.Lock())
        return coord, [WeishauptSensor(coord, desc, entry) for desc in DAILY_SNAPSHOTS]

    coordinator, sensors = create()
    assert len(sensors) == 7
    for sensor in sensors:
        assert sensor.description.key.endswith("_yesterday")
        assert sensor.state_class == SensorStateClass.TOTAL
        setattr(stats, sensor.description.key, 81)
    for desc in STATISTICS_ENTITIES:
        if isinstance(desc, SensorDescription) and desc.params == ENERGY:
            running = WeishauptSensor(coordinator, desc, entry)
            assert running.state_class == SensorStateClass.TOTAL_INCREASING
            assert running.last_reset is None

    await coordinator.async_refresh()
    assert all(not sensor.available for sensor in sensors)
    now = midnight + timedelta(minutes=1)
    for sensor in sensors:
        setattr(stats, sensor.description.key, 76)
    await coordinator.async_refresh()
    for sensor in sensors:
        assert sensor.available and sensor.native_value == 76
        assert sensor.last_reset == midnight

    now = midnight + timedelta(hours=18)
    # Recreating the coordinator within the same day must give the same reset.
    coordinator, sensors = create()
    await coordinator.async_refresh()
    assert all(sensor.last_reset == midnight for sensor in sensors)
    tomorrow = midnight + timedelta(days=1)
    now = tomorrow + timedelta(seconds=20)
    stats.electric_energy_yesterday = 22
    await coordinator.async_refresh()
    assert all(sensor.native_value == 76 for sensor in sensors)
    assert all(sensor.last_reset == midnight for sensor in sensors)
    now = tomorrow + timedelta(minutes=2)
    device.async_update.return_value = SimpleNamespace(
        updated={"system"}, failed={"statistics": TimeoutError()}
    )
    await coordinator.async_refresh()
    assert all(not sensor.available for sensor in sensors)
    assert all(sensor.last_reset == midnight for sensor in sensors)
    device.async_update.return_value = success
    await coordinator.async_refresh()
    for sensor in sensors:
        expected = 22 if sensor.description.key == "electric_energy_yesterday" else 76
        assert sensor.native_value == expected
        assert sensor.last_reset == tomorrow
        assert sensor.last_reset.timestamp() - midnight.timestamp() == hours * 3600

    now = midnight + timedelta(hours=23)
    await coordinator.async_refresh()
    assert all(sensor.last_reset == tomorrow for sensor in sensors)


async def test_recorder_sums_daily_amounts_once(hass: HomeAssistant) -> None:
    """Exercise HA's statistics compiler with only the database boundary mocked."""
    entry = MagicMock(data={CONF.MAC: "example"})
    key = "electric_energy_yesterday"
    desc = next(field for field in DAILY_SNAPSHOTS if field.key == key)
    coord = MagicMock(yesterday={}, statistics_day=None)
    sensor = WeishauptSensor(coord, desc, entry)
    entity_id = "sensor.test_yesterday"
    day = datetime(2026, 12, 17, tzinfo=ZONE)
    previous: dict[str, Any] = {
        "sum": 100.0,
        "state": 23.0,
        "last_reset": day.timestamp(),
    }

    for offset, amount, expected in (
        (1, 22, 122),
        (1, 22, 122),
        (2, 22, 144),
        (3, 0, 144),
        (4, 26, 170),
    ):
        start = day + timedelta(days=offset)
        coord.statistics_day = start
        coord.yesterday[key] = amount
        assert sensor.last_reset is not None
        state = State(
            entity_id,
            str(sensor.native_value),
            {
                "state_class": sensor.state_class,
                "device_class": sensor.device_class,
                "unit_of_measurement": sensor.native_unit_of_measurement,
                "last_reset": sensor.last_reset.isoformat(),
            },
        )
        with (
            patch.object(recorder, "_get_sensor_states", return_value=[state]),
            patch.object(recorder, "get_instance"),
            patch.object(
                recorder.history,
                "get_full_significant_states_with_session",
                return_value={entity_id: [state]},
            ),
            patch.object(
                recorder.statistics, "get_metadata_with_session", return_value={}
            ),
            patch.object(
                recorder.statistics,
                "get_latest_short_term_statistics_with_session",
                return_value={entity_id: [previous]},
            ),
        ):
            result = recorder.compile_statistics(
                hass, MagicMock(), start, start + timedelta(minutes=5), {}
            )
        stat = result.platform_stats[0]["stat"]
        assert stat["sum"] == expected
        assert stat["last_reset"] is not None
        previous = {**stat, "last_reset": stat["last_reset"].timestamp()}
