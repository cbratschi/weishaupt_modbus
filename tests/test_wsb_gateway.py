"""Offline WSB tests for Modbus gateway exceptions at the I/O inputs."""

import asyncio
from collections.abc import Callable
from datetime import timedelta
import logging
from types import MappingProxyType, SimpleNamespace

from modbus_connection.exceptions import (
    GatewayPathUnavailableError,
    ModbusConnectionError,
    ModbusExceptionError,
    ModbusTimeoutError,
)
import pytest

from custom_components.weishaupt_modbus.const import CONF, CONST
from custom_components.weishaupt_modbus.wsb_modbus.coordinator import (
    WeishauptCoordinator,
)
from custom_components.weishaupt_modbus.wsb_modbus.descriptions.all import get_entities
from custom_components.weishaupt_modbus.wsb_modbus.entities import WeishauptSensor
from custom_components.weishaupt_modbus.wsb_modbus.weishaupt_modbus_client.model.device import (
    Weishaupt,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import EntityPlatform

IO = {
    35101: "sensor_sg_ready_1",
    35102: "sensor_sg_ready_2",
    35103: "sensor_input_output_h1_2",
    35104: "sensor_output_h1_3",
    35107: "sensor_input_de1",
    35108: "sensor_input_de2",
}


class GatewayUnit:
    """Reject selected addresses while retaining the normal WSB register map."""

    def __init__(self) -> None:
        """Set up six live WSB signals and controllable fault conditions."""
        self.words = {30003: 65535, 30004: 65535, 35103: 0x800A, 35104: 0x800B}
        self.rejected: set[int] = set()
        self.offline = False
        self.requests: list[tuple[int, int]] = []
        self.failure: Callable[[], Exception] = lambda: ModbusExceptionError.from_code(
            10, "gateway path"
        )

    async def read_input_registers(self, address: int, count: int) -> list[int]:
        """Record the request and optionally simulate a Modbus exception."""
        assert 1 <= count <= 5
        self.requests.append((address, count))
        if self.offline or self.rejected.intersection(range(address, address + count)):
            raise self.failure()
        return [self.words.get(a, 0) for a in range(address, address + count)]

    async def read_holding_registers(self, address: int, count: int) -> list[int]:
        """Exercise the independent WSB settings report."""
        return await self.read_input_registers(address, count)

    def check_io(self) -> None:
        """Only the normal six one-word reads, with no additional probes."""
        assert [(a, n) for a, n in self.requests if 35101 <= a <= 35108] == [
            (address, 1) for address in IO
        ]
        self.requests.clear()


def _make_coordinator(hass: HomeAssistant, unit: GatewayUnit) -> WeishauptCoordinator:
    device = Weishaupt(unit, ("system", "io", "wsb_pump_settings"), wsb_read_only=True)
    return WeishauptCoordinator(hass, device, asyncio.Lock())


def _make_entry() -> ConfigEntry:
    entry: ConfigEntry = ConfigEntry(
        data={CONF.WSB_READ_ONLY: True, CONF.MAC: "fixture"},
        discovery_keys=MappingProxyType({}),
        domain=CONST.DOMAIN,
        entry_id="gateway-fixture",
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Gateway fixture",
        unique_id=None,
        version=1,
    )
    entry.runtime_data = SimpleNamespace(wsb_coordinator=None)
    return entry


def _io_sensors(
    coordinator: WeishauptCoordinator, entry: ConfigEntry | None = None
) -> dict[str, WeishauptSensor]:
    entry = entry or _make_entry()
    return {
        desc.key: WeishauptSensor(coordinator, desc, entry)
        for desc in get_entities(entry)
        if desc.key in IO.values()
    }


@pytest.mark.parametrize("address", IO)
async def test_partial_gateway_error(hass: HomeAssistant, address: int) -> None:
    """A previously valid word must not leak through a partial update."""
    unit = GatewayUnit()
    coordinator = _make_coordinator(hass, unit)
    sensors = _io_sensors(coordinator)
    assert len(sensors) == len(IO)
    await coordinator.async_refresh()
    unit.check_io()
    assert all(s.available and s.native_value is not None for s in sensors.values())

    unit.rejected = {address}
    other = 35102 if address == 35101 else 35101
    unit.words[other] = 1
    await coordinator.async_refresh()
    unit.check_io()
    assert bool(coordinator.last_update_success)
    assert coordinator.data.updated == {"system", "io", "wsb_pump_settings"}
    assert len(coordinator.data.failed) == 1
    assert isinstance(
        next(iter(coordinator.data.failed.values())), GatewayPathUnavailableError
    )
    assert {key for key, s in sensors.items() if not s.available} == {IO[address]}
    assert sensors[IO[address]].native_value is None
    assert sensors[IO[other]].native_value == 1

    unit.rejected.clear()
    await coordinator.async_refresh()
    unit.check_io()
    assert coordinator.data.complete
    assert all(s.available and s.native_value is not None for s in sensors.values())


async def test_startup_outage_and_recovery(hass: HomeAssistant) -> None:
    """Recover partial, whole I/O and total outages without rebuilding the device."""
    unit = GatewayUnit()
    coordinator = _make_coordinator(hass, unit)
    sensors = _io_sensors(coordinator)
    unit.rejected = {35101, 35107}
    await coordinator.async_refresh()
    unit.check_io()
    assert sum(s.available for s in sensors.values()) == 4
    assert len(coordinator.failed_reports) == 2

    unit.rejected = set(IO)
    await coordinator.async_refresh()
    assert coordinator.data.updated == {"system", "wsb_pump_settings"}
    assert coordinator.data.failed.keys() == {"io"}
    unit.check_io()
    assert not any(s.available for s in sensors.values())

    unit.offline = True
    await coordinator.async_refresh()
    assert not bool(coordinator.last_update_success)
    assert not any(s.available for s in sensors.values())
    unit.check_io()

    unit.offline = False
    unit.rejected.clear()
    await coordinator.async_refresh()
    assert bool(coordinator.last_update_success)
    assert not coordinator.failed_reports
    assert all(s.available for s in sensors.values())


@pytest.mark.parametrize(
    "failure",
    [
        lambda: ModbusTimeoutError("timeout"),
        lambda: ModbusExceptionError.from_code(2, "illegal address"),
        lambda: ModbusExceptionError.from_code(6, "busy"),
        lambda: ModbusExceptionError.from_code(11, "no reply"),
    ],
)
async def test_other_errors_still_fail_the_report(
    failure: Callable[[], Exception],
) -> None:
    """Only a path-unavailable response permits an incomplete I/O report."""
    unit = GatewayUnit()
    unit.failure = failure
    unit.rejected = {35102}
    device = Weishaupt(unit, ("system", "io"), wsb_read_only=True)
    report = await device.async_update()
    assert report.updated == {"system"}
    assert report.failed.keys() == {"io"}
    assert unit.requests[-1] == (35102, 1)


async def test_connection_errors_propagate() -> None:
    """A failed connection stops the poll immediately."""
    unit = GatewayUnit()
    unit.failure = lambda: ModbusConnectionError("link down")
    unit.rejected = {35101}
    device = Weishaupt(unit, ("system", "io"), wsb_read_only=True)
    with pytest.raises(ModbusConnectionError):
        await device.async_update()
    assert unit.requests[-1] == (35101, 1)


async def test_generic_profile_unchanged() -> None:
    """A non-WSB device retains its normal combined I/O report."""
    unit = GatewayUnit()
    unit.rejected = {35101}
    device = Weishaupt(unit, ("system", "io"))
    report = await device.async_update()
    assert report.updated == {"system"}
    assert report.failed.keys() == {"io"}


async def test_total_failure_at_startup(hass: HomeAssistant) -> None:
    """A cold gateway outage must fail setup without pruning any inputs."""
    unit = GatewayUnit()
    unit.offline = True
    coordinator = _make_coordinator(hass, unit)
    await coordinator.async_refresh()
    assert not bool(coordinator.last_update_success)
    assert coordinator.failed_reports.keys() == {"io", "system", "wsb_pump_settings"}
    unit.check_io()

    unit.offline = False
    await coordinator.async_refresh()
    unit.check_io()
    assert bool(coordinator.last_update_success)
    assert coordinator.data.complete
    assert all(s.available for s in _io_sensors(coordinator).values())


async def test_partial_report_notifications() -> None:
    """Notify once per successful poll with no previous value for a lost signal."""
    unit = GatewayUnit()
    device = Weishaupt(unit, ("io",), wsb_read_only=True)
    inputs = device.io_input
    seen = []
    inputs.add_update_listener(
        lambda: seen.append((inputs.sg_ready_1, inputs.input_de2))
    )
    unit.rejected = {35101}
    for value in (1, 0):
        unit.words[35108] = value
        report = await device.async_update()
        unit.check_io()
        assert report.failed.keys() == {"io.sg_ready_1"}
    unit.rejected.clear()
    assert (await device.async_update()).complete
    unit.check_io()
    assert seen == [(None, 1), (None, 0), (0, 0)]


async def test_gateway_error_outside_io_stays_isolated(hass: HomeAssistant) -> None:
    """Partial I/O must not mask a separate settings error or a later recovery."""
    unit = GatewayUnit()
    unit.rejected = {35101, 43103}
    coordinator = _make_coordinator(hass, unit)
    await coordinator.async_refresh()
    assert coordinator.data.updated == {"io", "system"}
    assert coordinator.failed_reports.keys() == {"io.sg_ready_1", "wsb_pump_settings"}
    unit.rejected.clear()
    await coordinator.async_refresh()
    assert coordinator.data.complete


async def test_ha_state_after_gateway_failure(hass: HomeAssistant) -> None:
    """The state machine must see a gap for just the rejected field."""
    unit = GatewayUnit()
    coordinator = _make_coordinator(hass, unit)
    await coordinator.async_refresh()
    entry = _make_entry()
    sensors = _io_sensors(coordinator, entry)
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=CONST.DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    platform.config_entry = entry
    for name, sensor in sensors.items():
        sensor.entity_id = f"sensor.{name}"
    await platform.async_add_entities(list(sensors.values()))
    original = {s.entity_id: s.unique_id for s in sensors.values()}
    assert len(platform.entities) == 6

    def state(address: int) -> str:
        current = hass.states.get(sensors[IO[address]].entity_id)
        assert current is not None
        return current.state

    assert state(35101) == "0"
    unit.rejected = {35101}
    unit.words[35102] = 1
    await coordinator.async_refresh()
    assert {a: state(a) for a in IO} == {
        35101: STATE_UNAVAILABLE,
        35102: "1",
        35103: "0",
        35104: "1",
        35107: "io_sensor_input_de1_0",
        35108: "io_sensor_input_de2_0",
    }
    unit.rejected.clear()
    unit.words[35101] = 1
    await coordinator.async_refresh()
    assert state(35101) == "1"
    assert {s.entity_id: s.unique_id for s in sensors.values()} == original
    await platform.async_reset()
