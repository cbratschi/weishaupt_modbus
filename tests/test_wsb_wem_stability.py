"""Replay incomplete WEM pages without connecting to a heat pump."""

import asyncio
from collections import Counter
from datetime import timedelta
import logging
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

from httpx import AsyncClient, MockTransport, Request, Response
import pytest
from weishaupt_webif_api.exceptions import ConnectionTimeoutError

from custom_components.weishaupt_modbus import sensor as sensor_platform
from custom_components.weishaupt_modbus.const import CONF, CONST
from custom_components.weishaupt_modbus.webif import wsb
from custom_components.weishaupt_modbus.webif.wsb import (
    WSB_FIELDS,
    WsbWebifConnection,
    WsbWebifCoordinator,
    WsbWebifOverview,
    WsbWebifSensor,
    wsb_route_store,
)
from custom_components.weishaupt_modbus.wsb_modbus.coordinator import (
    WeishauptCoordinator as WsbCoordinator,
)
from homeassistant.components.recorder.db_schema import StateAttributes
from homeassistant.components.sensor import recorder
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import restore_state
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.template import Template
from homeassistant.util.yaml import load_yaml

ROOT = "/settings_export.html"
PUMP_MENU = f"{ROOT}?stack=01"
PUMP = f"{PUMP_MENU},02"
INFO_MENU = f"{ROOT}?stack=03"
HEATER = f"{INFO_MENU},04"
HEAT_PUMP = f"{INFO_MENU},05"
HEATING_CIRCUIT = f"{INFO_MENU},06"
MAIN_HEATER = f"{ROOT}?stack=07"
MAIN_HEATING_CIRCUIT = f"{ROOT}?stack=08"
_STANDARD_ORDER = [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
_PRODUCTION_GAP = wsb._EXPORT_GAP_SECONDS


@pytest.fixture(autouse=True)
def isolate_recovery_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep recovery timing fixtures independent of the inter-page gap."""
    monkeypatch.setattr(wsb, "_EXPORT_GAP_SECONDS", 0)


def link(path: str, label: str) -> str:
    """Create an export menu link using synthetic stack codes."""
    return f'<a href="{path}"><h5>{label}</h5></a>'


def info(label: str, value: str) -> str:
    """Create a WEM Info row."""
    return f'<div class="nav-link browseobj"><h5>{label}</h5>{value}</div>'


class WemPages:
    """Return the recorded page shapes with synthetic values and link IDs."""

    def __init__(self, lock: asyncio.Lock) -> None:
        """Initialize a healthy controller."""
        self.lock = lock
        self._request = self._serve
        self.requests: list[str] = []
        self.requests_sent = 0
        self.export_requests = 0
        self.next_response: dict[str, str] = {}
        self.main_menu = (
            link(PUMP_MENU, "Wärmepumpe")
            + link(INFO_MENU, "Info")
            + link(MAIN_HEATER, "2. WEZ")
            + link(MAIN_HEATING_CIRCUIT, "Heizkreis")
        )
        self.pages = {
            ROOT: self.main_menu,
            PUMP_MENU: link(PUMP, "Pumpe"),
            PUMP: "<a>Regelungsart Heizen Konstantbetrieb</a>",
            INFO_MENU: (
                self.main_menu
                + link(HEATER, "2. WEZ")
                + link(HEAT_PUMP, "Wärmepumpe")
                + link(HEATING_CIRCUIT, "Heizkreis")
            ),
            MAIN_HEATER: self.main_menu,
            MAIN_HEATING_CIRCUIT: self.main_menu,
            HEATER: info("Betriebsstunden E1", "37 h"),
            HEAT_PUMP: (
                info("Ist Frequenz Verdichter", "20 Hz")
                + info("Volumenstrom", "1.0 m³/h")
            ),
            HEATING_CIRCUIT: info("AT Mittelwert", "7 °C"),
        }

    def begin_poll(self) -> None:
        """Reset the synthetic export budget."""
        self.requests_sent = self.export_requests = 0

    async def _serve(self, method: str, path: str) -> SimpleNamespace:
        """Serve only serialized read requests."""
        assert self.lock.locked()
        assert method == "GET"
        self.requests.append(path)
        self.requests_sent += 1
        self.export_requests += 1
        await asyncio.sleep(0)
        return SimpleNamespace(
            status_code=200, text=self.next_response.pop(path, self.pages[path])
        )


def populate_all_wem_reports(api: WemPages) -> None:
    """Populate the 26 live WSB fields with synthetic readings."""
    api.pages[PUMP] = "".join(
        f"<a>{label} {value}</a>"
        for label, value in (
            ("Regelungsart Heizen", "Konstantbetrieb"),
            ("Regelungsart WW", "Konstantbetrieb"),
            ("Regelungsart Kühlen", "Konstantbetrieb"),
            ("Funktion", "Zubringerpumpe"),
            ("Freigabe bei EVU-Sperre", "Aus"),
        )
    )
    api.pages[HEATING_CIRCUIT] = (
        info("AT Mittelwert", "7 °C")
        + info("AT Langzeitwert", "6 °C")
        + info("Vorlauftemperatur", "33 °C")
    )
    api.pages[HEAT_PUMP] = "".join(
        info(label, value)
        for label, value in (
            ("Volumenstrom", "1.0 m³/h"),
            ("Drehzahl Pumpe M1", "55 %"),
            ("Schaltspiele Verdichter", "50"),
            ("Schaltspiele Abtauen", "2"),
            ("Stellung Umschaltventil", "Heizkreis"),
            ("Soll Frequenz Verdichter", "22 Hz"),
            ("Ist Frequenz Verdichter", "20 Hz"),
            ("Betriebsstd. Verdichter", "210 h"),
            ("Solltemperatur", "35 °C"),
            ("Wärmetauscher AG Eintritt", "6 °C"),
            ("Wärmetauscher AG Mitte", "6 °C"),
            ("Druckgas", "60 °C"),
            ("Wärmetauscher Innen", "31 °C"),
            ("Kältemittel Innen", "28 °C"),
            ("Version WWP-SG", "V5.2 R14"),
            ("Version WWP-CPU", "V5.2 R14"),
            ("Aussengerät Variante", "WSB 8-B"),
        )
    )


async def setup_wem(tmp_path: Path) -> tuple[WemPages, WsbWebifCoordinator]:
    """Populate routes from a successful cold poll."""
    lock = asyncio.Lock()
    api = WemPages(lock)
    coordinator = WsbWebifCoordinator(
        HomeAssistant(str(tmp_path)), cast(WsbWebifConnection, api), lock
    )
    await coordinator.async_refresh()
    assert len(api.requests) == 7
    assert coordinator.data["compressor_frequency_actual"] == 20
    assert coordinator.data["electric_heater_1_operating_hours"] == 37
    api.requests.clear()
    return api, coordinator


@pytest.fixture
def skip_recovery_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise request and data contracts without waiting for the clock."""

    async def advance(_coordinator: WsbWebifCoordinator, _delay: int) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(WsbWebifCoordinator, "_wait_for_export_render", advance)


@pytest.mark.asyncio
async def test_cached_routes_bypass_incomplete_navigation(tmp_path: Path) -> None:
    """Keep receiving fresh values when a menu omits its child links."""
    api, coordinator = await setup_wem(tmp_path)
    api.pages[INFO_MENU] = api.main_menu
    api.pages[PUMP_MENU] = api.main_menu
    api.pages[HEAT_PUMP] = info("Ist Frequenz Verdichter", "22 Hz") + info(
        "Volumenstrom", "1.2 m³/h"
    )

    await coordinator.async_refresh()

    assert api.requests == [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
    assert coordinator.data["compressor_frequency_actual"] == 22
    assert coordinator.data["actual_flow_rate"] == 1.2
    assert coordinator.data["outdoor_temperature_average"] == 7
    assert coordinator.data["pump_regulation_heating"] == "constant_speed"


@pytest.mark.asyncio
async def test_cold_incomplete_info_does_not_follow_main_menu_links(
    tmp_path: Path,
) -> None:
    """The same label in the main menu is not a substitute for an Info link."""
    lock = asyncio.Lock()
    api = WemPages(lock)
    api.pages[INFO_MENU] = api.main_menu
    coordinator = WsbWebifCoordinator(
        HomeAssistant(str(tmp_path)), cast(WsbWebifConnection, api), lock
    )

    await coordinator.async_refresh()

    assert api.requests == [ROOT, PUMP_MENU, PUMP, INFO_MENU]
    assert coordinator.data == {"pump_regulation_heating": "constant_speed"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_one_partial_leaf_uses_one_saved_slot_for_fresh_data(
    tmp_path: Path,
) -> None:
    """Recover missing fields without polling the whole menu again."""
    api, coordinator = await setup_wem(tmp_path)
    api.next_response[HEAT_PUMP] = info("Volumenstrom", "1.2 m³/h")
    api.pages[HEAT_PUMP] = info("Ist Frequenz Verdichter", "23 Hz")

    await coordinator.async_refresh()

    assert len(api.requests) == 5
    assert Counter(api.requests)[HEAT_PUMP] == 2
    assert coordinator.data["compressor_frequency_actual"] == 23
    assert coordinator.data["actual_flow_rate"] == 1.2


@pytest.mark.asyncio
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_persistently_empty_pages_respect_budget_and_rediscover(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Expose a prolonged outage and accept relocated leaf URLs on recovery."""
    api, coordinator = await setup_wem(tmp_path)
    healthy = dict(api.pages)
    for path in (PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT):
        api.pages[path] = "<html><body>Incomplete</body></html>"

    await coordinator.async_refresh()

    assert len(api.requests) == 7
    assert max(Counter(api.requests).values()) == 2
    assert not bool(coordinator.last_update_success)
    assert "No supported WSB fields in WEM export after 7 export calls" in caplog.text
    assert "Info/2. WEZ (1 missing)" in caplog.text

    api.requests.clear()
    await coordinator.async_refresh()
    assert len(api.requests) == 7
    assert ROOT not in api.requests
    assert not bool(coordinator.last_update_success)

    api.requests.clear()
    api.pages = healthy
    updated_path = f"{INFO_MENU},07"
    api.pages[INFO_MENU] = api.pages[INFO_MENU].replace(HEAT_PUMP, updated_path)
    api.pages[updated_path] = api.pages.pop(HEAT_PUMP)

    await coordinator.async_refresh()

    assert len(api.requests) == 7
    assert updated_path in api.requests
    assert bool(coordinator.last_update_success)
    assert coordinator.data["compressor_frequency_actual"] == 20


@pytest.mark.asyncio
async def test_rejected_login_does_not_probe_cached_routes(tmp_path: Path) -> None:
    """Stop after the first warm request when WebIF requires authentication."""
    api, coordinator = await setup_wem(tmp_path)
    good_page = api.pages[PUMP]
    api.pages[PUMP] = "<title>Login</title>"

    await coordinator.async_refresh()

    assert api.requests == [PUMP]
    assert not bool(coordinator.last_update_success)
    api.requests.clear()
    api.pages[PUMP] = good_page
    await coordinator.async_refresh()
    assert len(api.requests) == 7
    assert api.requests[0] == ROOT


@pytest.mark.asyncio
async def test_firmware_change_in_cached_report_triggers_rediscovery(
    tmp_path: Path,
) -> None:
    """Learn firmware from a verified leaf and rediscover only on the next poll."""
    api, coordinator = await setup_wem(tmp_path)
    pump_report = api.pages[PUMP]
    api.pages[PUMP] = pump_report + "<p>WWP-CPU COM V5.2 Rev. 14</p>"
    await coordinator.async_refresh()
    assert coordinator.controller_firmware == "WWP-CPU COM V5.2 R14"
    assert len(api.requests) == 4
    api.requests.clear()

    api.pages[PUMP] = pump_report + "<p>WWP-CPU COM V5.2 Rev. 15</p>"
    await coordinator.async_refresh()
    assert coordinator.controller_firmware == "WWP-CPU COM V5.2 R15"
    assert len(api.requests) == 4

    api.requests.clear()
    await coordinator.async_refresh()
    assert api.requests[0] == ROOT
    assert len(api.requests) == 7


@pytest.mark.asyncio
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_persistent_report_failure_does_not_replay_old_values(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Refresh healthy reports while keeping fields from an absent report unavailable."""
    api, coordinator = await setup_wem(tmp_path)
    api.pages[HEAT_PUMP] = api.main_menu
    api.pages[HEATER] = info("Betriebsstunden E1", "38 h")

    await coordinator.async_refresh()

    assert len(api.requests) == 7
    assert bool(coordinator.last_update_success)
    assert coordinator.data["electric_heater_1_operating_hours"] == 38
    assert "compressor_frequency_actual" not in coordinator.data
    assert "Wärmepumpe (2 missing)" in caplog.text
    assert "navigation only=4" in caplog.text


@pytest.mark.asyncio
async def test_modbus_can_acquire_lock_between_wem_requests(tmp_path: Path) -> None:
    """Yield the shared lock to a waiting Modbus poll between export pages."""
    api, coordinator = await setup_wem(tmp_path)
    original = api._request
    entered = asyncio.Event()
    release = asyncio.Event()
    modbus_seen_after = []

    async def pause_first_leaf(method: str, path: str) -> SimpleNamespace:
        if path == PUMP:
            entered.set()
            await release.wait()
        return await original(method, path)

    async def modbus_poll() -> None:
        async with api.lock:
            modbus_seen_after.append(list(api.requests))

    api._request = pause_first_leaf
    refreshing = asyncio.create_task(coordinator.async_refresh())
    await asyncio.wait_for(entered.wait(), timeout=1)
    polling = asyncio.create_task(modbus_poll())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(refreshing, polling), timeout=1)

    assert modbus_seen_after == [[PUMP]]
    assert len(api.requests) == 4


@pytest.mark.asyncio
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_three_incomplete_reports_recover_within_one_poll(tmp_path: Path) -> None:
    """Replay one missed response each for the three report groups lost at 18:31."""
    api, coordinator = await setup_wem(tmp_path)
    populate_all_wem_reports(api)
    await coordinator.async_refresh()
    assert len(coordinator.data) == 26
    api.requests.clear()

    # Each failed first response looks like navigation, as seen on the wire.
    for path in (PUMP, HEATER, HEAT_PUMP):
        api.next_response[path] = api.main_menu
    api.pages[HEAT_PUMP] = api.pages[HEAT_PUMP].replace("20 Hz", "23 Hz")
    api.pages[HEATER] = info("Betriebsstunden E1", "38 h")
    await coordinator.async_refresh()

    assert len(coordinator.data) == 26
    assert coordinator.data["compressor_frequency_actual"] == 23
    assert coordinator.data["electric_heater_1_operating_hours"] == 38
    assert Counter(api.requests) == {
        PUMP: 2,
        HEATER: 2,
        HEAT_PUMP: 2,
        HEATING_CIRCUIT: 1,
    }


@pytest.mark.asyncio
async def test_transport_timeout_does_not_enter_cooldown_under_shared_lock(
    tmp_path: Path,
) -> None:
    """Stop after a transport error and keep earlier fresh fields available."""
    api, coordinator = await setup_wem(tmp_path)
    original = api._request

    async def fail_heater(method: str, path: str) -> SimpleNamespace:
        if path == HEATER:
            api.requests.append(path)
            raise ConnectionTimeoutError("synthetic timeout")
        return await original(method, path)

    api._request = fail_heater
    await coordinator.async_refresh()

    assert api.requests == [PUMP, HEATER]
    assert coordinator.data == {"pump_regulation_heating": "constant_speed"}
    assert not api.lock.locked()


@pytest.mark.asyncio
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_one_empty_poll_keeps_routes_and_retry_capacity(tmp_path: Path) -> None:
    """Recover all 26 readings if the same reports need retries next time."""
    api, coordinator = await setup_wem(tmp_path)
    populate_all_wem_reports(api)
    await coordinator.async_refresh()
    assert len(coordinator.data) == 26
    healthy = dict(api.pages)
    affected = (PUMP, HEAT_PUMP, HEATING_CIRCUIT)

    for path in affected:
        api.pages[path] = api.main_menu
    api.requests.clear()
    await coordinator.async_refresh()

    assert coordinator.data == {"electric_heater_1_operating_hours": 37}
    assert len(api.requests) == 7

    api.pages = healthy
    for path in affected:
        api.next_response[path] = api.main_menu
    api.pages[HEAT_PUMP] = api.pages[HEAT_PUMP].replace("1.0 m³/h", "1.3 m³/h")
    api.requests.clear()
    await coordinator.async_refresh()

    assert len(coordinator.data) == 26
    assert coordinator.data["actual_flow_rate"] == 1.3
    assert Counter(api.requests) == {
        PUMP: 2,
        HEATER: 1,
        HEAT_PUMP: 2,
        HEATING_CIRCUIT: 2,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_responses", [2, 3])
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_e1_recovers_in_spare_slots(tmp_path: Path, empty_responses: int) -> None:
    """Recover a delayed E1 report before the next five-minute poll."""
    api, coordinator = await setup_wem(tmp_path)
    populate_all_wem_reports(api)
    api.pages[HEATER] = info("Betriebsstunden E1", "38 h")
    original = api._request

    async def intermittently_empty(method: str, path: str) -> SimpleNamespace:
        if path == HEATER and api.requests.count(HEATER) < empty_responses:
            api.next_response[path] = api.main_menu
        return await original(method, path)

    api._request = intermittently_empty
    await coordinator.async_refresh()

    assert api.requests == [
        PUMP,
        HEATER,
        HEAT_PUMP,
        HEATING_CIRCUIT,
        *([HEATER] * empty_responses),
    ]
    assert coordinator.data["electric_heater_1_operating_hours"] == 38
    assert len(coordinator.data) == 26


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry_slot", [1, 6, 7])
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_session_replay_counts_towards_wire_limit(
    tmp_path: Path, expiry_slot: int
) -> None:
    """Count each login, redirect and export replay against the wire budget."""
    pages = WemPages(asyncio.Lock())
    populate_all_wem_reports(pages)
    wire = []
    all_requests = []
    expire = False

    def serve(request: Request) -> Response:
        all_requests.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/login.html":
            return Response(303, headers={"Location": "/home.html"})
        if request.url.path == "/home.html":
            return Response(200, text="Home")
        assert request.method == "GET"
        path = request.url.raw_path.decode("ascii")
        wire.append(path)
        if expire and len(wire) == expiry_slot:
            return Response(200, text='<input name="pass">')
        if expire and expiry_slot > 1 and path in (PUMP, HEATER, HEAT_PUMP):
            return Response(200, text=pages.main_menu)
        return Response(200, text=pages.pages[path])

    api = WsbWebifConnection(
        "example.invalid", "fixture", "fixture", request_delay=0, storage_path=tmp_path
    )
    coordinator = WsbWebifCoordinator(HomeAssistant(str(tmp_path)), api, pages.lock)
    async with AsyncClient(
        base_url="http://example.invalid",
        transport=MockTransport(serve),
        follow_redirects=True,
    ) as http:
        api._client = http
        await coordinator.async_refresh()
        assert len(wire) == len(all_requests) == api.requests_sent == 7
        assert len(coordinator.data) == 26

        wire.clear()
        all_requests.clear()
        expire = True
        await coordinator.async_refresh()
        assert api.export_requests == len(wire)
        assert len(all_requests) == api.requests_sent == 7
        if expiry_slot == 1:
            assert wire == [PUMP, PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
            assert all_requests[1:3] == [("POST", "/login.html"), ("GET", "/home.html")]
            assert len(coordinator.data) == 26
        elif expiry_slot == 6:
            assert wire == [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT, PUMP, HEATER]
            assert all_requests[-1] == ("POST", "/login.html")
            assert len(coordinator.data) == 3
        else:
            assert wire == [
                PUMP,
                HEATER,
                HEAT_PUMP,
                HEATING_CIRCUIT,
                PUMP,
                HEATER,
                HEAT_PUMP,
            ]
            assert all(method == "GET" for method, _ in all_requests)
            assert len(coordinator.data) == 3

        wire.clear()
        all_requests.clear()
        expire = False
        await coordinator.async_refresh()
        assert wire == [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
        assert len(all_requests) == api.requests_sent == 4
        assert len(coordinator.data) == 26


@pytest.mark.asyncio
async def test_cold_authenticated_poll_continues_discovery_after_budget(
    tmp_path: Path,
) -> None:
    """Use the next poll for discovery that does not fit alongside a login."""
    pages = WemPages(asyncio.Lock())
    populate_all_wem_reports(pages)
    requests: list[tuple[str, str]] = []
    authenticated = False

    def serve(request: Request) -> Response:
        nonlocal authenticated
        path = request.url.raw_path.decode("ascii")
        requests.append((request.method, path))
        if request.method == "POST" and path == "/login.html":
            authenticated = True
            return Response(303, headers={"Location": "/home.html"})
        if path == "/home.html":
            return Response(200, text="Home")
        if not authenticated:
            return Response(200, text='<input name="pass">')
        return Response(200, text=pages.pages[path])

    api = WsbWebifConnection(
        "example.invalid", "fixture", "fixture", request_delay=0, storage_path=tmp_path
    )
    coordinator = WsbWebifCoordinator(HomeAssistant(str(tmp_path)), api, pages.lock)
    async with AsyncClient(
        base_url="http://example.invalid",
        transport=MockTransport(serve),
        follow_redirects=True,
    ) as http:
        api._client = http
        await coordinator.async_refresh()
        assert len(requests) == api.requests_sent == 7
        assert api.export_requests == 5
        assert len(coordinator.data) == 5
        assert "pump_regulation_heating" in coordinator.data

        requests.clear()
        await coordinator.async_refresh()
        assert len(requests) == api.requests_sent == api.export_requests == 6
        assert len(coordinator.data) == 26


_HEADER_ONLY = "<html><body><p>WWP-CPU COM V5.2 Rev. 14</p></body></html>"


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["first_two_slots", "pump_and_e1_pages"])
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_standard_order_recovers_transient_but_not_persistent_failures(
    tmp_path: Path, cause: str
) -> None:
    """Exercise both hypotheses against otherwise identical controller data."""
    pages = WemPages(asyncio.Lock())
    populate_all_wem_reports(pages)
    requests: list[str] = []
    failing: list[str] = []
    warm = False

    def serve(request: Request) -> Response:
        assert pages.lock.locked()
        path = request.url.raw_path.decode("ascii")
        requests.append(path)
        first_slots = cause == "first_two_slots" and len(requests) <= 2
        same_pages = cause == "pump_and_e1_pages" and path in {PUMP, HEATER}
        if warm and (first_slots or same_pages):
            failing.append(path)
            return Response(200, text=_HEADER_ONLY)
        return Response(200, text=pages.pages[path])

    api = WsbWebifConnection(
        "example.invalid", "fixture", "fixture", request_delay=0, storage_path=tmp_path
    )
    coordinator = WsbWebifCoordinator(HomeAssistant(str(tmp_path)), api, pages.lock)
    async with AsyncClient(
        base_url="http://example.invalid", transport=MockTransport(serve)
    ) as http:
        api._client = http
        await coordinator.async_refresh()
        assert len(requests) == 7 and len(coordinator.data) == 26
        warm = True

        for _ in range(2):
            requests.clear()
            failing.clear()
            await coordinator.async_refresh()
            assert requests[:4] == _STANDARD_ORDER
            if cause == "first_two_slots":
                assert failing == _STANDARD_ORDER[:2]
                assert len(coordinator.data) == 26
                assert len(requests) == api.requests_sent == 6
            else:
                assert set(failing) == {PUMP, HEATER}
                assert len(coordinator.data) == 20
                assert len(requests) == api.requests_sent == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_render_gap", [False, True])
async def test_fixed_gap_keeps_modbus_and_wire_budget(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    needs_render_gap: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use real HTTP hooks with synthetic time and verify successive polls."""
    monkeypatch.setattr(wsb, "_EXPORT_GAP_SECONDS", _PRODUCTION_GAP)
    pages = WemPages(asyncio.Lock())
    populate_all_wem_reports(pages)
    wire: list[tuple[str, str, float]] = []
    now = 0.0
    modbus_turns = 0
    warm = False
    expire = False

    def serve(request: Request) -> Response:
        assert pages.lock.locked()
        path = request.url.raw_path.decode("ascii")
        previous = wire[-1][2] if wire else None
        wire.append((request.method, path, now))
        if request.method == "POST":
            return Response(303, headers={"Location": "/home.html"})
        if path == "/home.html":
            return Response(200, text="Home")
        if expire and len(wire) == 1:
            return Response(200, text='<input name="pass">')
        if warm and needs_render_gap and previous is not None and now - previous < 3:
            return Response(200, text=_HEADER_ONLY)
        return Response(200, text=pages.pages[path])

    async def quiet_time(delay: float) -> None:
        nonlocal now, modbus_turns
        assert not pages.lock.locked()
        async with pages.lock:
            modbus_turns += 1
        now += delay

    api = WsbWebifConnection(
        "example.invalid", "fixture", "fixture", request_delay=0, storage_path=tmp_path
    )
    hass = HomeAssistant(str(tmp_path))
    coordinator = WsbWebifCoordinator(hass, api, pages.lock)
    with (
        patch.object(coordinator, "_wait_for_export_render", new=quiet_time),
        patch.object(hass.loop, "time", side_effect=lambda: now),
        caplog.at_level(logging.DEBUG, logger=wsb.__name__),
    ):
        async with AsyncClient(
            base_url="http://example.invalid",
            transport=MockTransport(serve),
            follow_redirects=True,
        ) as http:
            api._client = http
            await coordinator.async_refresh()
            assert len(wire) == 7
            warm = True

            for index in range(4):
                wire.clear()
                started = now
                expire = index == 3 and not needs_render_gap
                await coordinator.async_refresh()
                if expire:
                    assert len(wire) == api.requests_sent == 7
                    assert wire[1:3] == [
                        ("POST", "/login.html", started),
                        ("GET", "/home.html", started),
                    ]
                    exports = wire[3:]
                else:
                    assert len(wire) == api.requests_sent == 4
                    exports = wire
                assert [path for _, path, _ in exports] == _STANDARD_ORDER
                assert [timestamp - started for _, _, timestamp in exports] == [
                    0,
                    3,
                    6,
                    9,
                ]
                assert len(coordinator.data) == 26
                assert (
                    f"(longer_gap) used {len(wire)} HTTP requests and got 26 fields"
                    in caplog.text
                )

    assert modbus_turns == 12


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blank_seconds", "waits", "request_count", "available"),
    [
        (0, [], 4, 26),
        (10, [12], 5, 26),
        (28, [12, 24], 6, 26),
        (150, [12, 24, 120], 7, 26),
        (180, [12, 24, 120], 7, 0),
    ],
)
async def test_timed_header_only_burst(
    tmp_path: Path,
    blank_seconds: int,
    waits: list[int],
    request_count: int,
    available: int,
) -> None:
    """Let a burst of blank exports pass without raising the wire request limit."""
    pages = WemPages(asyncio.Lock())
    populate_all_wem_reports(pages)
    wire = []
    modbus_during_wait = []
    elapsed = blank_seconds

    def serve(request: Request) -> Response:
        nonlocal elapsed
        assert request.method == "GET"
        assert pages.lock.locked()
        path = request.url.raw_path.decode("ascii")
        wire.append(path)
        elapsed += 1
        page = _HEADER_ONLY if elapsed <= blank_seconds else pages.pages[path]
        return Response(200, text=page)

    async def wait_for_render(delay: int) -> None:
        nonlocal elapsed
        async with pages.lock:
            modbus_during_wait.append(delay)
        elapsed += delay

    api = WsbWebifConnection(
        "example.invalid", "fixture", "fixture", request_delay=0, storage_path=tmp_path
    )
    coordinator = WsbWebifCoordinator(HomeAssistant(str(tmp_path)), api, pages.lock)
    async with AsyncClient(
        base_url="http://example.invalid", transport=MockTransport(serve)
    ) as http:
        api._client = http
        await coordinator.async_refresh()
        assert len(wire) == 7 and len(coordinator.data) == 26
        wire.clear()
        elapsed = 0
        pages.pages[HEAT_PUMP] = pages.pages[HEAT_PUMP].replace("1.0 m³/h", "1.3 m³/h")
        with patch.object(coordinator, "_wait_for_export_render", new=wait_for_render):
            await coordinator.async_refresh()

        assert len(wire) == api.export_requests == request_count
        assert modbus_during_wait == waits
        if available:
            assert bool(coordinator.last_update_success)
            assert len(coordinator.data) == available
            assert coordinator.data["actual_flow_rate"] == 1.3
        else:
            assert not bool(coordinator.last_update_success)

        wire.clear()
        elapsed = blank_seconds
        await coordinator.async_refresh()
        assert wire == [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
        assert bool(coordinator.last_update_success) and len(coordinator.data) == 26


@pytest.mark.parametrize(
    ("affected_reports", "blank_seconds"),
    [
        pytest.param(((HEAT_PUMP, "firmware header"),), 75, id="header-75s"),
        pytest.param(((HEAT_PUMP, "navigation"),), 75, id="navigation-75s"),
        pytest.param(((HEATING_CIRCUIT, "navigation"),), 75, id="circuit-75s"),
        pytest.param(((HEATING_CIRCUIT, "partial report"),), 75, id="partial-75s"),
        pytest.param(((HEAT_PUMP, "firmware header"),), 120, id="header-120s"),
        pytest.param(((HEAT_PUMP, "navigation"),), 150, id="navigation-150s"),
        pytest.param(((HEATING_CIRCUIT, "partial report"),), 150, id="partial-150s"),
        pytest.param(
            (
                (PUMP, "navigation"),
                (HEAT_PUMP, "firmware header"),
                (HEATING_CIRCUIT, "partial report"),
            ),
            150,
            id="three-reports-150s",
        ),
    ],
)
async def test_incomplete_reports_recover_within_one_poll(
    tmp_path: Path,
    affected_reports: tuple[tuple[str, str], ...],
    blank_seconds: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Give partially or fully missing reports time to recover within one poll."""
    pages = WemPages(asyncio.Lock())
    populate_all_wem_reports(pages)
    elapsed = 0
    degraded = False
    wire = []
    waits = []
    incomplete_pages = {
        "firmware header": _HEADER_ONLY,
        "navigation": pages.main_menu,
        "partial report": info("AT Mittelwert", "7 °C"),
    }
    blank_report_by_path = {
        report: incomplete_pages[reply_kind] for report, reply_kind in affected_reports
    }

    def serve(request: Request) -> Response:
        nonlocal elapsed
        assert request.method == "GET"
        assert pages.lock.locked()
        path = request.url.raw_path.decode("ascii")
        wire.append(path)
        elapsed += 1
        if degraded and path in blank_report_by_path and elapsed <= blank_seconds:
            return Response(200, text=blank_report_by_path[path])
        return Response(200, text=pages.pages[path])

    async def wait_for_render(delay: int) -> None:
        nonlocal elapsed
        async with pages.lock:
            waits.append(delay)
        elapsed += delay

    api = WsbWebifConnection(
        "example.invalid", "fixture", "fixture", request_delay=0, storage_path=tmp_path
    )
    coordinator = WsbWebifCoordinator(HomeAssistant(str(tmp_path)), api, pages.lock)
    async with AsyncClient(
        base_url="http://example.invalid", transport=MockTransport(serve)
    ) as http:
        api._client = http
        await coordinator.async_refresh()
        assert len(wire) == 7 and len(coordinator.data) == 26
        wire.clear()
        elapsed = 0
        degraded = True
        pages.pages[HEAT_PUMP] = pages.pages[HEAT_PUMP].replace("1.0 m³/h", "1.3 m³/h")
        pages.pages[HEATING_CIRCUIT] = pages.pages[HEATING_CIRCUIT].replace(
            "33 °C", "34 °C"
        )

        with (
            caplog.at_level(logging.DEBUG, logger=WsbWebifCoordinator.__module__),
            patch.object(coordinator, "_wait_for_export_render", new=wait_for_render),
        ):
            await coordinator.async_refresh()

        assert bool(coordinator.last_update_success) and len(coordinator.data) == 26
        assert coordinator.data["actual_flow_rate"] == 1.3
        assert coordinator.data["reported_supply_temperature"] == 34
        affected_paths = [report for report, _ in affected_reports]
        assert wire[:4] == [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
        assert wire[4:] == (affected_paths * 3)[:3]
        assert len(wire) == api.export_requests == 7
        assert waits == [12, 24, 120]
        assert elapsed == 163
        diagnostics = [
            record.getMessage()
            for record in caplog.records
            if record.name == WsbWebifCoordinator.__module__
            and record.getMessage().startswith("WSB WEM report ")
        ]
        assert sum(" recovered " in message for message in diagnostics) == len(
            affected_reports
        )
        assert all(
            "fields missing" in message or " recovered " in message
            for message in diagnostics
        )
        assert all(
            "stack=" not in message and "example.invalid" not in message
            for message in diagnostics
        )


def make_wsb_entry(host: str = "example.invalid") -> ConfigEntry:
    """Create a native HA entry with a stable identity across restarts."""
    return ConfigEntry(
        data={CONF.HOST: host, CONF.WSB_READ_ONLY: True},
        discovery_keys=MappingProxyType({}),
        domain=CONST.DOMAIN,
        entry_id="wsb-fixture",
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="WSB fixture",
        unique_id=None,
        version=1,
    )


async def add_wem_sensors(
    hass: HomeAssistant,
    coordinator: WsbWebifCoordinator,
    entry: ConfigEntry,
) -> EntityPlatform:
    """Register the actual entities with HA, including its state writer."""
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=CONST.DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    # Register the test entry without starting the separate Modbus platform.
    hass.config_entries._entries[entry.entry_id] = entry
    platform.config_entry = entry
    entry.runtime_data = SimpleNamespace(
        weishaupt_coordinator=MagicMock(spec=WsbCoordinator),
        wsb_coordinator=coordinator,
        webif_coordinator=None,
    )
    sensors: list[Any] = []
    with patch.object(sensor_platform, "get_wsb_entities", return_value=[]):
        await sensor_platform.async_setup_entry(
            hass, entry, MagicMock(side_effect=sensors.extend)
        )
    assert sum(isinstance(s, WsbWebifOverview) for s in sensors) == 1
    for sensor in sensors:
        if isinstance(sensor, WsbWebifSensor):
            sensor.entity_id = f"sensor.wem_{sensor.field.key}"
    await platform.async_add_entities(sensors)
    assert len(platform.entities) == len(WSB_FIELDS) + 1
    return platform


OVERVIEW = "sensor.weishaupt_wem_overview"


def state_for(hass: HomeAssistant, key: str) -> State:
    """Each test entity must already have a state in HA."""
    current = hass.states.get(key)
    assert current is not None
    return current


async def display_rows(hass: HomeAssistant, expected: str) -> dict:
    """Let the batched overview write finish and check the HA representation."""
    await asyncio.sleep(0)
    state = state_for(hass, OVERVIEW)
    assert state.state == expected
    assert "state_class" not in state.attributes
    stored = StateAttributes.shared_attrs_bytes_from_event(
        MagicMock(data={"new_state": state}), None
    )
    assert b"wem_readings" not in stored
    rows = state.attributes["wem_readings"]
    assert isinstance(rows, dict)
    return rows


def compile_window(hass: HomeAssistant, rows: list[State]) -> dict:
    """Use HA's sensor compiler with one history window and no persistent DB."""
    entity_id = rows[-1].entity_id
    start = rows[0].last_updated + timedelta(seconds=1)
    with (
        patch.object(recorder, "_get_sensor_states", return_value=[rows[-1]]),
        patch.object(recorder, "get_instance"),
        patch.object(
            recorder.history,
            "get_full_significant_states_with_session",
            return_value={entity_id: rows},
        ),
        patch.object(recorder.statistics, "get_metadata_with_session", return_value={}),
        patch.object(
            recorder.statistics,
            "get_latest_short_term_statistics_with_session",
            return_value={},
        ),
    ):
        stats = recorder.compile_statistics(
            hass, MagicMock(), start, start + timedelta(minutes=5), {}
        ).platform_stats
    return dict(stats[0]["stat"]) if stats else {}


@pytest.mark.usefixtures("skip_recovery_wait")
async def test_wem_card_and_recorder(hass: HomeAssistant) -> None:
    """Render the supplied Lovelace template with HA's real state and Jinja."""
    entry = make_wsb_entry()
    api = WemPages(asyncio.Lock())
    populate_all_wem_reports(api)
    coordinator = WsbWebifCoordinator(
        hass, cast(WsbWebifConnection, api), api.lock, config_entry=entry
    )
    platform = await add_wem_sensors(hass, coordinator, entry)
    path = Path(__file__).parents[1] / "dashboards" / "wsb-wem-de.yaml"
    config = load_yaml(str(path))
    assert isinstance(config, dict)
    assert config["entity_id"] == OVERVIEW
    card = Template(config["content"], hass)

    def render() -> str:
        return str(card.async_render(parse_result=False))

    assert "26 ohne Messung" in render()
    await coordinator.async_refresh()
    live = await display_rows(hass, "current")
    assert len(live) == 26
    assert api.requests_sent == 7
    text = render()
    assert "26 von 26 aktuell" in text
    assert "Konstantbetrieb" in text and "1 m³/h" in text
    assert "—" not in text and "Veraltet" not in text
    for group in (
        "Heizkreis",
        "Wärmepumpe",
        "Betriebsstunden und Schaltspiele",
        "Umwälzpumpe",
        "Gerät",
    ):
        assert text.count(f"| {group} | Wert |") == 1
    freq = "sensor.wem_compressor_frequency_actual"
    assert compile_window(hass, [state_for(hass, freq)])["mean"] == 20
    verified = coordinator.verified_at["compressor_frequency_actual"]
    healthy = dict(api.pages)
    api.pages[HEAT_PUMP] = healthy[HEAT_PUMP].replace("20 Hz", "--")
    await coordinator.async_refresh()
    missing = await display_rows(hass, "stale")
    assert len(missing) == 26
    assert api.requests_sent <= 7
    assert "25 von 26 aktuell" in render()
    assert "20 Hz<br>**Veraltet**" in render()
    assert render().count("**Veraltet**") == 1
    stale = state_for(hass, freq)
    assert stale.state == STATE_UNAVAILABLE
    assert not compile_window(hass, [stale])
    assert missing["compressor_frequency_actual"]["wem_last_verified"] == verified

    # Only the three heating circuit values refresh in this failure pattern.
    for path_key in (HEAT_PUMP, PUMP, HEATER):
        api.pages[path_key] = _HEADER_ONLY
    await coordinator.async_refresh()
    partial = await display_rows(hass, "stale")
    assert len(partial) == 26 and api.requests_sent == 7
    assert "3 von 26 aktuell" in render()
    assert render().count("**Veraltet**") == 23
    assert partial["compressor_frequency_actual"]["wem_last_verified"] == verified

    # All four pages can fail at once. Never replay display values as samples.
    for path_key in _STANDARD_ORDER:
        api.pages[path_key] = _HEADER_ONLY
    await coordinator.async_refresh()
    await display_rows(hass, "stale")
    assert api.requests_sent <= 7
    assert "0 von 26 aktuell" in render()
    assert render().count("**Veraltet**") == 26
    assert "—" not in render()
    eligible = [
        state_for(hass, key)
        for key in platform.entities
        if "state_class" in state_for(hass, key).attributes
        and not key.endswith("electric_heater_2_operating_hours")
    ]
    assert len(eligible) == 17
    for state in eligible:
        assert state.state == STATE_UNAVAILABLE
        assert not compile_window(hass, [state])

    api.pages = healthy
    api.pages[HEAT_PUMP] = healthy[HEAT_PUMP].replace("20 Hz", "Aus")
    await coordinator.async_refresh()
    await display_rows(hass, "current")
    assert api.requests_sent <= 7
    assert "0 Hz" in render() and "Veraltet" not in render()
    recovered = state_for(hass, freq)
    later = State(
        freq,
        recovered.state,
        recovered.attributes,
        last_updated=stale.last_updated + timedelta(minutes=4),
    )
    assert compile_window(hass, [stale, later])["mean"] == 0
    await coordinator.async_shutdown()


@pytest.mark.usefixtures("skip_recovery_wait")
async def test_wem_values_survive_partial_and_total_export_outages(
    hass: HomeAssistant,
) -> None:
    """Keep held values in the overview only, including during total outages."""
    entry = make_wsb_entry()
    api = WemPages(asyncio.Lock())
    populate_all_wem_reports(api)
    coordinator = WsbWebifCoordinator(
        hass, cast(WsbWebifConnection, api), api.lock, config_entry=entry
    )
    platform = await add_wem_sensors(hass, coordinator, entry)
    entities = {
        sensor.field.key: sensor
        for sensor in platform.entities.values()
        if isinstance(sensor, WsbWebifSensor)
    }
    assert not await display_rows(hass, "waiting")
    assert {
        state_for(hass, sensor.entity_id).state for sensor in entities.values()
    } == {STATE_UNAVAILABLE}

    await coordinator.async_refresh()
    confirmed_at = coordinator.verified_at.copy()
    fresh_values = dict(coordinator.data)
    initial = await display_rows(hass, "current")
    assert len(initial) == len(fresh_values) == 26
    assert all(not row["wem_stale"] for row in initial.values())
    unverified = entities.keys() - fresh_values.keys()
    assert len(unverified) == 1
    assert all(
        state_for(hass, entities[key].entity_id).attributes["wem_stale"] is False
        for key in fresh_values
    )

    healthy = dict(api.pages)
    api.pages[PUMP] = api.main_menu
    api.pages[HEATER] = _HEADER_ONLY
    api.pages[HEAT_PUMP] = healthy[HEAT_PUMP].replace("1.0 m³/h", "1.3 m³/h")
    await coordinator.async_refresh()
    assert api.requests_sent == api.export_requests == 7
    dropped = fresh_values.keys() - coordinator.data.keys()
    assert len(dropped) == 6
    assert "electric_heater_1_operating_hours" in dropped
    assert "pump_regulation_heating" in dropped
    partial = await display_rows(hass, "stale")
    assert len(partial) == 26
    assert {k for k, row in partial.items() if row["wem_stale"]} == dropped
    for key in dropped:
        sensor = entities[key]
        assert sensor.native_value is None
        assert state_for(hass, sensor.entity_id).state == STATE_UNAVAILABLE
        assert partial[key]["value"] == fresh_values[key]
        assert partial[key]["wem_last_verified"] == confirmed_at[key]
        assert not initial[key]["wem_stale"]
    flow = state_for(hass, entities["actual_flow_rate"].entity_id)
    assert flow.attributes["wem_stale"] is False
    assert flow.state == "1.3"

    async def fail(*_args: object) -> None:
        assert api.lock.locked()
        raise ConnectionTimeoutError("fixture")

    with patch.object(api, "_request", new=fail):
        await coordinator.async_refresh()
        assert not bool(coordinator.last_update_success)
        offline = await display_rows(hass, "stale")
        assert len(offline) == 26
        for key, value in fresh_values.items():
            sensor = entities[key]
            assert sensor.native_value is None
            assert state_for(hass, sensor.entity_id).state == STATE_UNAVAILABLE
            assert offline[key]["value"] == (
                1.3 if key == "actual_flow_rate" else value
            )
            assert offline[key]["wem_stale"] is True
            if key in dropped:
                assert offline[key]["wem_last_verified"] == confirmed_at[key]
        for key in unverified:
            assert state_for(hass, entities[key].entity_id).state == STATE_UNAVAILABLE

    api.pages = healthy
    api.pages[HEATER] = info("Betriebsstunden E1", "38 h")
    await coordinator.async_refresh()
    assert api.requests_sent == 4
    restored = await display_rows(hass, "current")
    assert len(restored) == 26
    assert all("wem_last_verified" not in row for row in restored.values())
    assert entities["electric_heater_1_operating_hours"].native_value == 38
    for key in fresh_values:
        state = state_for(hass, entities[key].entity_id)
        assert state.attributes["wem_stale"] is False
        assert "wem_last_verified" not in state.attributes
    await coordinator.async_shutdown()


@pytest.mark.parametrize("same_source", [True, False])
async def test_wem_restores_native_values_from_storage(
    hass: HomeAssistant, same_source: bool
) -> None:
    """Restore all previously verified values from disk only for their source."""
    entry = make_wsb_entry()
    api = WemPages(asyncio.Lock())
    populate_all_wem_reports(api)
    coordinator = WsbWebifCoordinator(
        hass, cast(WsbWebifConnection, api), api.lock, config_entry=entry
    )
    platform = await add_wem_sensors(hass, coordinator, entry)
    await coordinator.async_refresh()
    confirmed_at = coordinator.verified_at.copy()
    assert len(coordinator.data) == 26

    def ids(current: EntityPlatform) -> dict[str, str]:
        result = {}
        for key, sensor in current.entities.items():
            assert sensor.registry_entry is not None
            result[key] = sensor.registry_entry.id
        return result

    registry_ids = ids(platform)
    await restore_state.async_get(hass).async_dump_states()
    await coordinator.async_shutdown()
    await platform.async_reset()
    await restore_state.async_get(hass).async_load()

    if not same_source:
        entry = make_wsb_entry("other.example.invalid")
    restarted = WsbWebifCoordinator(
        hass, cast(WsbWebifConnection, api), api.lock, config_entry=entry
    )
    restored = await add_wem_sensors(hass, restarted, entry)
    assert getattr(restarted, "data", None) is None
    assert registry_ids == ids(restored)
    rows = await display_rows(hass, "stale" if same_source else "waiting")
    assert len(rows) == (26 if same_source else 0)
    for key, sensor in restored.entities.items():
        if not isinstance(sensor, WsbWebifSensor):
            continue
        assert sensor.native_value is None
        assert state_for(hass, key).state == STATE_UNAVAILABLE
        field = sensor.field.key
        expected = coordinator.data.get(field)
        if same_source and expected is not None:
            assert rows[field]["value"] == expected
            assert type(rows[field]["value"]) is type(expected)
            assert rows[field]["wem_stale"] is True
            assert rows[field]["wem_last_verified"] == confirmed_at[field]
        else:
            assert field not in rows
    if same_source:
        # Save and restore once more with only unavailable states in HA.
        await restore_state.async_get(hass).async_dump_states()
        await restored.async_reset()
        await restore_state.async_get(hass).async_load()
        await add_wem_sensors(hass, restarted, entry)
        assert await display_rows(hass, "stale") == rows
    await restarted.async_shutdown()


@pytest.mark.parametrize("burst_seconds", [0, 28])
async def test_restart_reuses_verified_routes_within_wire_budget(
    hass: HomeAssistant, tmp_path: Path, burst_seconds: int
) -> None:
    """A new coordinator can recover every reading on its first poll."""
    entry = make_wsb_entry()
    pages = WemPages(asyncio.Lock())
    populate_all_wem_reports(pages)
    pages.pages[ROOT] = _HEADER_ONLY + pages.main_menu
    wire = []
    waits = []
    restarting = False
    elapsed = 0

    def serve(request: Request) -> Response:
        nonlocal elapsed
        assert request.method == "GET"
        assert pages.lock.locked()
        path = request.url.raw_path.decode("ascii")
        wire.append(path)
        if restarting:
            elapsed += 1
            if elapsed <= burst_seconds:
                return Response(200, text=_HEADER_ONLY)
            if burst_seconds == 0 and path == HEAT_PUMP and wire.count(HEAT_PUMP) == 1:
                return Response(200, text=_HEADER_ONLY)
        return Response(200, text=pages.pages[path])

    async def wait_for_render(delay: int) -> None:
        nonlocal elapsed
        async with pages.lock:
            waits.append(delay)
        elapsed += delay

    api = WsbWebifConnection(
        "example.invalid", "fixture", "fixture", request_delay=0, storage_path=tmp_path
    )
    async with AsyncClient(
        base_url="http://example.invalid", transport=MockTransport(serve)
    ) as http:
        api._client = http
        coordinator = WsbWebifCoordinator(hass, api, pages.lock, config_entry=entry)
        await coordinator.async_refresh()
        assert len(wire) == 7 and len(coordinator.data) == 26
        stored = await wsb_route_store(hass, entry.entry_id).async_load()
        assert stored is not None and len(stored["reports"]) == 4
        assert {key for report in stored["reports"].values() for key in report} == {
            "path",
            "fields",
        }

        await coordinator.async_shutdown()
        wire.clear()
        restarting = True
        pages.pages[HEAT_PUMP] = pages.pages[HEAT_PUMP].replace("1.0 m³/h", "1.3 m³/h")
        restarted = WsbWebifCoordinator(hass, api, pages.lock, config_entry=entry)
        with patch.object(restarted, "_wait_for_export_render", new=wait_for_render):
            await restarted.async_refresh()

        assert restarted.last_update_success
        assert len(restarted.data) == 26
        assert restarted.data["actual_flow_rate"] == 1.3
        assert wire[:5] == [ROOT, PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
        assert len(wire) == api.export_requests == (7 if burst_seconds else 6)
        assert waits == ([12, 24] if burst_seconds else [12])
        await restarted.async_shutdown()


@pytest.mark.parametrize("change", ["firmware", "endpoint", "route", "no_header"])
async def test_restart_ignores_unverified_cache(
    hass: HomeAssistant, change: str
) -> None:
    """Discover afresh if the stored routes cannot be used safely."""
    entry = make_wsb_entry()
    api = WemPages(asyncio.Lock())
    populate_all_wem_reports(api)
    api.pages[ROOT] = _HEADER_ONLY + api.main_menu

    coordinator = WsbWebifCoordinator(
        hass, cast(WsbWebifConnection, api), api.lock, config_entry=entry
    )
    await coordinator.async_refresh()
    await coordinator.async_shutdown()
    store = wsb_route_store(hass, entry.entry_id)
    cached = await store.async_load()
    assert cached is not None
    if change == "firmware":
        api.pages[ROOT] = api.pages[ROOT].replace("Rev. 14", "Rev. 15")
    elif change == "endpoint":
        entry = make_wsb_entry("other.example.invalid")
    elif change == "route":
        next(iter(cached["reports"].values()))["path"] = "/other.html"
        await store.async_save(cached)
    else:
        api.pages[ROOT] = api.main_menu

    api.requests.clear()
    restarted = WsbWebifCoordinator(
        hass, cast(WsbWebifConnection, api), api.lock, config_entry=entry
    )
    await restarted.async_refresh()
    assert api.requests == [
        ROOT,
        PUMP_MENU,
        PUMP,
        INFO_MENU,
        HEATER,
        HEAT_PUMP,
        HEATING_CIRCUIT,
    ]
    assert restarted.last_update_success and len(restarted.data) == 26
    await restarted.async_shutdown()


@pytest.mark.asyncio
async def test_coordinator_serializes_refreshes_during_render_wait(
    tmp_path: Path,
) -> None:
    """Keep a queued manual refresh outside the current poll budget."""
    api, coordinator = await setup_wem(tmp_path)
    populate_all_wem_reports(api)
    api.next_response[PUMP] = _HEADER_ONLY
    paused = asyncio.Event()
    resume = asyncio.Event()

    async def wait_for_render(_delay: int) -> None:
        paused.set()
        await resume.wait()

    with patch.object(coordinator, "_wait_for_export_render", new=wait_for_render):
        scheduled = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(paused.wait(), timeout=1)
        manual = asyncio.create_task(coordinator.async_refresh())
        await asyncio.sleep(0)
        assert api.requests == [PUMP]
        resume.set()
        await asyncio.wait_for(asyncio.gather(scheduled, manual), timeout=1)
    assert api.requests[:5] == [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT, PUMP]
    assert api.requests[5:] == [PUMP, HEATER, HEAT_PUMP, HEATING_CIRCUIT]
    assert api.export_requests == 4
    assert len(coordinator.data) == 26 and coordinator.last_update_success


@pytest.mark.asyncio
async def test_shutdown_interrupts_render_wait(tmp_path: Path) -> None:
    """A shutdown wakes a delayed poll before another GET can be sent."""
    api, coordinator = await setup_wem(tmp_path)
    api.next_response[PUMP] = _HEADER_ONLY
    entered = asyncio.Event()
    original_wait = coordinator._wait_for_export_render

    async def signal_wait(delay: int) -> None:
        entered.set()
        await original_wait(delay)

    with patch.object(coordinator, "_wait_for_export_render", new=signal_wait):
        refresh = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(entered.wait(), timeout=1)
        await coordinator.async_shutdown()
        await asyncio.wait_for(refresh, timeout=1)
    assert isinstance(coordinator.last_exception, asyncio.CancelledError)
    assert api.requests == [PUMP]


@pytest.mark.asyncio
async def test_busy_controller_aborts_without_render_wait(tmp_path: Path) -> None:
    """A busy HTTP response stops the poll without retrying or waiting."""
    api, coordinator = await setup_wem(tmp_path)
    original = api._request

    async def busy(method: str, path: str) -> SimpleNamespace:
        result = await original(method, path)
        result.status_code = 503
        return result

    api._request = busy
    with patch.object(coordinator, "_wait_for_export_render") as wait:
        await coordinator.async_refresh()
    assert api.requests == [PUMP]
    assert not bool(coordinator.last_update_success)
    wait.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_confirmation_belongs_to_each_page(tmp_path: Path) -> None:
    """An E1 retry must not re-date the pump or other Info fields."""
    api, coordinator = await setup_wem(tmp_path)
    api.next_response[HEATER] = _HEADER_ONLY
    start = wsb.dt_util.utcnow()
    with patch.object(
        wsb.dt_util,
        "utcnow",
        side_effect=lambda: start + timedelta(seconds=len(api.requests) * 30),
    ):
        await coordinator.async_refresh()
    assert api.requests == [*_STANDARD_ORDER, HEATER]
    for key, index in (
        ("pump_regulation_heating", 1),
        ("compressor_frequency_actual", 3),
        ("electric_heater_1_operating_hours", 5),
    ):
        assert (
            coordinator.verified_at[key]
            == (start + timedelta(seconds=index * 30)).isoformat()
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("skip_recovery_wait")
async def test_retry_confirms_only_returned_fields(tmp_path: Path) -> None:
    """Combine partial pages while retaining each original confirmation."""
    api, coordinator = await setup_wem(tmp_path)
    api.next_response[HEAT_PUMP] = info("Ist Frequenz Verdichter", "22 Hz")
    api.pages[HEAT_PUMP] = info("Volumenstrom", "1.2 m³/h")
    start = wsb.dt_util.utcnow()
    with patch.object(
        wsb.dt_util,
        "utcnow",
        side_effect=lambda: start + timedelta(seconds=len(api.requests) * 30),
    ):
        await coordinator.async_refresh()
    assert api.requests == [*_STANDARD_ORDER, HEAT_PUMP]
    assert coordinator.data["compressor_frequency_actual"] == 22
    assert coordinator.data["actual_flow_rate"] == 1.2
    assert (
        coordinator.verified_at["compressor_frequency_actual"]
        == (start + timedelta(seconds=90)).isoformat()
    )
    assert (
        coordinator.verified_at["actual_flow_rate"]
        == (start + timedelta(seconds=150)).isoformat()
    )
