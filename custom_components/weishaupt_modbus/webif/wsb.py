"""Read optional WSB values that do not have a verified Modbus mapping."""

import asyncio
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
import logging
import math
import re
from typing import TypedDict

from bs4 import BeautifulSoup
from httpx import AsyncClient, Request
from weishaupt_webif_api import WebifConnection
from weishaupt_webif_api.exceptions import (
    McuResourceError,
    SessionExpiredError,
    WeishauptWebifError,
)

from custom_components.weishaupt_modbus.configentry import (
    MyConfigEntry,
    entity_identity,
)
from custom_components.weishaupt_modbus.const import CONF, CONST
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfFrequency,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)
_ROOT = "/settings_export.html"
WSB_REQUEST_DELAY_SECONDS = 1.0
_REQUEST_TIMEOUT = 10
_MAX_HTTP_REQUESTS = 7
# Save the last retry for longer periods of incomplete reports.
_RENDER_RECOVERY_DELAYS = (12, 24, 120)
_INFO_ROW_SELECTOR = "div.nav-link.browseobj"
_EXPORT_LINK = re.compile(r"/settings_export\.html\?stack=[0-9a-fA-F,]+")
_CONTROLLER_FIRMWARE = re.compile(r"\bWWP-CPU COM V(\d+\.\d+) Rev\.\s*(\d+)\b")
_FLOW_VALUE = re.compile(r"(\d+(?:[.,]\d+)?)\s*m\s*[3³]\s*/\s*h")
_TEMPERATURE_VALUE = re.compile(r"([+−-]?\d+(?:[.,]\d+)?)\s*°\s*C")
_FREQUENCY_VALUE = re.compile(r"(\d+(?:[.,]\d+)?)\s*Hz")
_UNSIGNED_VALUE = re.compile(r"[0-9]{1,12}")
_REPORT_FAILURES = (OSError, ValueError, WeishauptWebifError)


@dataclass(frozen=True)
class WsbField:
    """One named WEM value and its entity identity."""

    report: str
    key: str
    label: str
    unit: str | None = None
    choices: tuple[tuple[str, str], ...] = ()
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT
    aliases: tuple[str, ...] = ()
    text_pattern: str | None = None


def _temperature(report: str, key: str, label: str, *aliases: str) -> WsbField:
    return WsbField(
        report,
        key,
        label,
        UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        aliases=aliases,
    )


_PUMP_REGULATION = (
    ("Konstantbetrieb", "constant_speed"),
    ("Volumenstrom", "flow_rate"),
)
_PUMP_SETTINGS = (
    WsbField(
        "heat_pump",
        "pump_regulation_heating",
        "Regelungsart Heizen",
        choices=_PUMP_REGULATION,
    ),
    WsbField(
        "heat_pump",
        "pump_regulation_hot_water",
        "Regelungsart WW",
        choices=_PUMP_REGULATION,
    ),
    WsbField(
        "heat_pump",
        "pump_regulation_cooling",
        "Regelungsart Kühlen",
        choices=_PUMP_REGULATION,
    ),
    WsbField(
        "heat_pump",
        "pump_function",
        "Funktion",
        choices=(("Zubringerpumpe", "feed_pump"), ("HK-Pumpe", "heating_circuit_pump")),
    ),
    WsbField(
        "heat_pump",
        "pump_utility_lock_release",
        "Freigabe bei EVU-Sperre",
        choices=(("Aus", "off"), ("Ein", "on")),
    ),
)
_HEATER_COUNTERS = (
    WsbField(
        "second_heat_source",
        "electric_heater_1_operating_hours",
        "Betriebsstunden E1",
        UnitOfTime.HOURS,
    ),
    WsbField(
        "second_heat_source",
        "electric_heater_2_operating_hours",
        "Betriebsstunden E2",
        UnitOfTime.HOURS,
    ),
)
_HEAT_PUMP_INFO = (
    WsbField(
        "heat_pump",
        "actual_flow_rate",
        "Volumenstrom",
        UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
    ),
    WsbField("heat_pump", "actual_pump_speed", "Drehzahl Pumpe M1", PERCENTAGE),
    WsbField(
        "heat_pump",
        "compressor_starts",
        "Schaltspiele Verdichter",
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    WsbField(
        "heat_pump",
        "defrost_cycles",
        "Schaltspiele Abtauen",
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    WsbField(
        "heat_pump",
        "diverter_valve_position",
        "Stellung Umschaltventil",
        choices=(("Heizkreis", "heating_circuit"), ("Warmwasser", "hot_water")),
    ),
    WsbField(
        "heat_pump",
        "compressor_frequency_target",
        "Soll Frequenz Verdichter",
        UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
    ),
    WsbField(
        "heat_pump",
        "compressor_frequency_actual",
        "Ist Frequenz Verdichter",
        UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
    ),
    WsbField(
        "heat_pump",
        "compressor_operating_hours",
        "Betriebsstd. Verdichter",
        UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    _temperature("heat_pump", "reported_target_temperature", "Solltemperatur"),
    _temperature(
        "heat_pump",
        "outdoor_heat_exchanger_inlet_temperature",
        "Wärmetauscher AG Eintritt",
        "Wärmetauscher AG Eintrit",
    ),
    _temperature(
        "heat_pump",
        "outdoor_heat_exchanger_middle_temperature",
        "Wärmetauscher AG Mitte",
    ),
    _temperature(
        "heat_pump",
        "compressor_discharge_temperature",
        "Druckgas",
        "Druckgastemperatur",
    ),
    _temperature(
        "heat_pump", "indoor_heat_exchanger_temperature", "Wärmetauscher Innen"
    ),
    _temperature("heat_pump", "indoor_refrigerant_temperature", "Kältemittel Innen"),
    WsbField(
        "heat_pump",
        "system_unit_version",
        "Version WWP-SG",
        state_class=None,
        text_pattern=r"V\d+(?:\.\d+)+(?:\s+(?:R|Rev\.\s*)\d+)?",
    ),
    WsbField(
        "heat_pump",
        "control_board_version",
        "Version WWP-CPU",
        state_class=None,
        text_pattern=r"V\d+(?:\.\d+)+(?:\s+(?:R|Rev\.\s*)\d+)?",
    ),
    WsbField(
        "heat_pump",
        "outdoor_unit_variant",
        "Außengerät Variante",
        state_class=None,
        aliases=("Aussengerät Variante",),
        text_pattern=r"WSB \d{1,2}(?:[- ][A-Za-z0-9]+)*",
    ),
)
_HEATING_CIRCUIT_INFO = (
    _temperature("heating_circuit", "outdoor_temperature_average", "AT Mittelwert"),
    _temperature("heating_circuit", "outdoor_temperature_long_term", "AT Langzeitwert"),
    _temperature("heating_circuit", "reported_supply_temperature", "Vorlauftemperatur"),
)
WSB_FIELDS = _PUMP_SETTINGS + _HEATER_COUNTERS + _HEAT_PUMP_INFO + _HEATING_CIRCUIT_INFO
_FIELD_KEYS = frozenset(field.key for field in WSB_FIELDS)


def _menu(page: BeautifulSoup, label: str, *, parent: str | None = None) -> str:
    links = [
        str(link["href"])
        for link in page.find_all("a", href=_EXPORT_LINK)
        if _EXPORT_LINK.fullmatch(str(link["href"]))
        and " ".join(link.stripped_strings) == label
        and (parent is None or str(link["href"]).startswith(parent + ","))
    ]
    if not links:
        raise ValueError(f"Missing WEM menu {label}")
    # The navigation repeats top-level labels on child pages. Scope a child
    # lookup to its own stack before preferring the last matching link.
    return links[-1]


def _pump_values(page: BeautifulSoup) -> dict[str, int | float | str]:
    labels = [" ".join(anchor.stripped_strings) for anchor in page.find_all("a")]
    values: dict[str, int | float | str] = {}
    for field in _PUMP_SETTINGS:
        choices = dict(field.choices)
        prefix = field.label + " "
        matches = [
            label.removeprefix(prefix) for label in labels if label.startswith(prefix)
        ]
        if len(matches) == 1 and matches[0] in choices:
            values[field.key] = choices[matches[0]]
    return values


def _info_values(
    page: BeautifulSoup, fields: tuple[WsbField, ...]
) -> dict[str, int | float | str]:
    rows: dict[str, list[str]] = {}
    for row in page.select(_INFO_ROW_SELECTOR):
        if heading := row.find("h5"):
            label = heading.get_text(" ", strip=True)
            raw = row.get_text(" ", strip=True).removeprefix(label).strip()
            rows.setdefault(label, []).append(raw)

    values: dict[str, int | float | str] = {}
    for field in fields:
        matches = [
            value
            for label in (field.label, *field.aliases)
            for value in rows.get(label, ())
        ]
        if (
            len(matches) == 1
            and (value := _parse_info_value(field, matches[0])) is not None
        ):
            values[field.key] = value
    return values


def _parse_info_value(field: WsbField, raw: str) -> int | float | str | None:
    if field.choices:
        return dict(field.choices).get(raw)
    if field.text_pattern is not None:
        return raw if re.fullmatch(field.text_pattern, raw) else None
    if field.unit == PERCENTAGE:
        if (match := re.fullmatch(r"(\d{1,3})\s*%", raw)) and int(match[1]) <= 100:
            return int(match[1])
        return None
    if field.unit == UnitOfTime.HOURS:
        match = re.fullmatch(r"([0-9]{1,12})\s*h", raw)
        return int(match[1]) if match else None
    if field.unit is None:
        return int(raw) if _UNSIGNED_VALUE.fullmatch(raw) else None

    if field.unit == UnitOfFrequency.HERTZ and raw == "Aus":
        return 0
    patterns: dict[str, re.Pattern[str]] = {
        UnitOfTemperature.CELSIUS: _TEMPERATURE_VALUE,
        UnitOfFrequency.HERTZ: _FREQUENCY_VALUE,
        UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR: _FLOW_VALUE,
    }
    if (pattern := patterns.get(field.unit)) and (match := pattern.fullmatch(raw)):
        value = float(match[1].replace(",", ".").replace("−", "-"))
        if math.isfinite(value) and (
            field.unit != UnitOfTemperature.CELSIUS or -50 <= value <= 200
        ):
            return value
    return None


def _incomplete_reply_kind(page: BeautifulSoup, has_values: bool) -> str:
    """Describe an incomplete reply without logging controller content."""
    if has_values:
        return "partial report"
    if page.select_one(_INFO_ROW_SELECTOR):
        return "rows without usable fields"
    if page.find("a", href=_EXPORT_LINK):
        return "navigation only"
    if _CONTROLLER_FIRMWARE.search(page.get_text(" ", strip=True)):
        return "firmware header only"
    return "no report content"


def _hour_values(page: BeautifulSoup) -> dict[str, int | float | str]:
    return _info_values(page, _HEATER_COUNTERS)


def _heat_pump_values(page: BeautifulSoup) -> dict[str, int | float | str]:
    return _info_values(page, _HEAT_PUMP_INFO)


def _heating_circuit_values(page: BeautifulSoup) -> dict[str, int | float | str]:
    return _info_values(page, _HEATING_CIRCUIT_INFO)


_PUMP_REPORT = ("Pumpe", _pump_values)
_E1_REPORT = ("2. WEZ", _hour_values)
_HEAT_PUMP_REPORT = ("Wärmepumpe", _heat_pump_values)
_HEATING_CIRCUIT_REPORT = ("Heizkreis", _heating_circuit_values)
type _ReportParser = Callable[[BeautifulSoup], dict[str, int | float | str]]

_REPORT_PAGES = (
    ("Wärmepumpe", (_PUMP_REPORT,)),
    ("Info", (_E1_REPORT, _HEAT_PUMP_REPORT, _HEATING_CIRCUIT_REPORT)),
)
_EXPORT_GAP_SECONDS = 3.0
_REPORT_KEYS = frozenset(
    (parent, child) for parent, pages in _REPORT_PAGES for child, _ in pages
)


class _HttpBudgetExhausted(WeishauptWebifError):
    """No HTTP requests remain in this poll."""


class _WemAuthenticationRequired(WeishauptWebifError):
    """The export endpoint did not return an authenticated page."""


@dataclass(frozen=True)
class _ReportRoute:
    """A leaf URL that has returned recognized data on this controller."""

    path: str
    fields: frozenset[str]
    empty_polls: int = 0


class _SavedReport(TypedDict):
    path: str
    fields: list[str]


class _SavedRoutes(TypedDict):
    endpoint: str
    firmware: str
    reports: dict[str, _SavedReport]


def wsb_route_store(hass: HomeAssistant, entry_id: str) -> Store[_SavedRoutes]:
    """Open the versioned discovery cache for a single WSB entry."""
    return Store(hass, 1, f"{CONST.DOMAIN}.{entry_id}.wsb_routes", atomic_writes=True)


class WsbWebifConnection(WebifConnection):
    """Limit all WSB requests on the wire, including login and redirects."""

    _poll_sends = 0
    export_requests = 0

    def begin_poll(self) -> None:
        """Direct export requests bypass the library's update_all budget."""
        self._poll_sends = self.export_requests = 0

    @property
    def requests_sent(self) -> int:
        """Count actual wire sends for this export poll only."""
        return self._poll_sends

    async def _get_client(self) -> AsyncClient:
        client = await super()._get_client()
        hooks = client.event_hooks["request"]
        if self._count_request not in hooks:
            hooks.append(self._count_request)
        return client

    async def _count_request(self, request: Request) -> None:
        if self.requests_sent >= _MAX_HTTP_REQUESTS:
            raise _HttpBudgetExhausted
        self._poll_sends += 1
        _LOGGER.debug(
            "WSB WEM sends HTTP request %d (%s)", self.requests_sent, request.method
        )
        if request.method == "GET" and request.url.path == _ROOT:
            self.export_requests += 1


class WsbWebifCoordinator(DataUpdateCoordinator[dict[str, int | float | str]]):
    """Keep WEM availability independent of the Modbus coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: WsbWebifConnection | None,
        mcu_lock: asyncio.Lock,
        *,
        config_entry: MyConfigEntry | None = None,
    ) -> None:
        """Set up WEM polling."""
        super().__init__(
            hass,
            _LOGGER,
            name="Weishaupt WSB WEM",
            config_entry=config_entry,
            update_interval=timedelta(minutes=5),
        )
        self.api = api
        self.mcu_lock = mcu_lock
        self.controller_firmware: str | None = None
        self.verified_at: dict[str, str] = {}
        self._poll_number = 0
        self._routes: dict[tuple[str, str], _ReportRoute] = {}
        self._last_partial_poll: str | None = None
        self._shutdown_started = asyncio.Event()
        self._route_store = (
            wsb_route_store(hass, config_entry.entry_id) if config_entry else None
        )
        self._route_endpoint = (
            sha256(config_entry.data[CONF.HOST].encode()).hexdigest()
            if config_entry
            else ""
        )
        self._route_cache_checked = False
        self._saved_routes: _SavedRoutes | None = None

    async def _restore_routes(self, firmware: str | None) -> None:
        """Reuse discovered routes when this controller reports the same firmware."""
        if self._route_store is None or self._route_cache_checked:
            return
        self._route_cache_checked = True
        if firmware is None:
            return
        try:
            data = await self._route_store.async_load()
        except (
            HomeAssistantError,
            KeyError,
            NotImplementedError,
            OSError,
            TypeError,
        ) as err:
            _LOGGER.debug(
                "WSB WEM discovery cache unavailable (%s)", type(err).__name__
            )
            return
        if (
            not isinstance(data, dict)
            or data.get("endpoint") != self._route_endpoint
            or data.get("firmware") != firmware
            or not isinstance(reports := data.get("reports"), dict)
        ):
            return

        routes = {}
        for parent, child in _REPORT_KEYS:
            report = reports.get(f"{parent}/{child}")
            if (
                not isinstance(report, dict)
                or not isinstance(path := report.get("path"), str)
                or not _EXPORT_LINK.fullmatch(path)
                or "," not in path
                or not isinstance(fields := report.get("fields"), list)
                or not fields
                or not all(
                    isinstance(field, str) and field in _FIELD_KEYS for field in fields
                )
            ):
                return
            routes[parent, child] = _ReportRoute(path, frozenset(fields))
        if len({route.path for route in routes.values()}) != len(_REPORT_KEYS):
            return

        self._routes = routes
        self._saved_routes = data

    async def _save_routes(self, values: dict[str, int | float | str]) -> None:
        """Save only complete route discovery, without storing readings."""
        if (
            self._route_store is None
            or self.controller_firmware is None
            or _REPORT_KEYS - self._routes.keys()
            or any(route.fields - values.keys() for route in self._routes.values())
        ):
            return
        record: _SavedRoutes = {
            "endpoint": self._route_endpoint,
            "firmware": self.controller_firmware,
            "reports": {
                f"{parent}/{child}": {
                    "path": route.path,
                    "fields": sorted(route.fields),
                }
                for (parent, child), route in self._routes.items()
            },
        }
        if record != self._saved_routes:
            await self._route_store.async_save(record)
            self._saved_routes = record

    def _update_controller_firmware(self, firmware: str) -> None:
        if firmware == self.controller_firmware:
            return
        if self.controller_firmware is not None:
            self._routes.clear()
        self.controller_firmware = firmware
        if self.config_entry is not None:
            registry = dr.async_get(self.hass)
            for device in dr.async_entries_for_config_entry(
                registry, self.config_entry.entry_id
            ):
                registry.async_update_device(device.id, sw_version=firmware)

    async def async_shutdown(self) -> None:
        """Cancel render recovery waits when HA stops this coordinator."""
        self._shutdown_started.set()
        await super().async_shutdown()

    async def async_close(self) -> None:
        """Stop WEM requests before closing the shared HTTP session."""
        api, self.api = self.api, None
        await self.async_shutdown()
        if api is not None:
            async with self.mcu_lock:
                await api.close()

    async def _get_page(self, path: str) -> BeautifulSoup:
        # The pinned client handles pacing and reauthentication. The profile
        # follows only same-device export menu links and never submits settings.
        async with self.mcu_lock, asyncio.timeout(_REQUEST_TIMEOUT):
            if self.api is None:
                raise ValueError("WEM is disabled")
            response = await self.api._request("GET", path)  # noqa: SLF001
        if response.status_code in (401, 403):
            raise _WemAuthenticationRequired("WEM authentication required")
        if response.status_code in (429, 503):
            raise McuResourceError("WEM export endpoint is busy")
        if response.status_code != 200:
            raise ValueError("WEM export unavailable")
        page = BeautifulSoup(response.text, "html.parser")
        if page.select_one('input[name="pass"]') or (
            page.title and page.title.get_text(strip=True).casefold() == "login"
        ):
            raise _WemAuthenticationRequired("WEM export returned a login page")
        return page

    async def _async_update_data(self) -> dict[str, int | float | str]:
        api = self.api
        if api is None:
            return {}

        api.begin_poll()
        started = self.hass.loop.time()
        self._poll_number += 1
        warm = self._routes.keys() >= _REPORT_KEYS
        profile = "longer_gap" if warm else "discovery"
        gap = _EXPORT_GAP_SECONDS if warm else 0
        _LOGGER.debug("WSB WEM poll %d starts (%s)", self._poll_number, profile)

        incomplete_replies: Counter[str] = Counter()
        firmware: str | None = None
        expected = {key: route.fields for key, route in self._routes.items()}
        previous_export_finished: float | None = None

        async def get_page(path: str) -> BeautifulSoup:
            nonlocal firmware, previous_export_finished
            if api.requests_sent >= _MAX_HTTP_REQUESTS:
                raise _HttpBudgetExhausted
            if gap and previous_export_finished is not None:
                remaining = previous_export_finished + gap - self.hass.loop.time()
                if remaining > 0:
                    # Give Modbus the shared lock while the WEM controller rests.
                    await self._wait_for_export_render(remaining)
            try:
                page = await self._get_page(path)
            finally:
                previous_export_finished = self.hass.loop.time()
            if match := _CONTROLLER_FIRMWARE.search(page.get_text(" ", strip=True)):
                firmware = f"WWP-CPU COM V{match[1]} R{match[2]}"
                if path == _ROOT:
                    self._update_controller_firmware(firmware)
            return page

        values: dict[str, int | float | str] = {}
        verified_at: dict[str, str] = {}
        interruption = None
        try:
            # A warm poll can spend all spare calls on incomplete leaves.
            # Verified exports also carry the firmware header.
            root = None if warm else await get_page(_ROOT)
            if root is not None:
                await self._restore_routes(firmware)
                expected.update(
                    {key: route.fields for key, route in self._routes.items()}
                )
            await self._read_reports(
                get_page,
                root,
                values,
                incomplete_replies,
                started,
                verified_at=verified_at,
            )
        except _REPORT_FAILURES as err:
            # Further requests after a transport failure can wait through the
            # client's cooldown while holding the controller lock.
            if isinstance(err, (_WemAuthenticationRequired, SessionExpiredError)):
                self._routes.clear()
            interruption = type(err).__name__
            if not values:
                raise UpdateFailed(
                    f"WEM export unavailable ({interruption}) "
                    f"after {api.export_requests} export calls "
                    f"({api.requests_sent} HTTP requests)"
                ) from None
        finally:
            _LOGGER.debug(
                "WSB WEM poll %d (%s) used %d HTTP requests and got %d fields",
                self._poll_number,
                profile,
                api.requests_sent,
                len(values),
            )

        if firmware is not None:
            self._update_controller_firmware(firmware)

        incomplete = [
            f"{parent}/{child} ({len(fields - values.keys())} missing)"
            for (parent, child), fields in sorted(expected.items())
            if fields - values.keys()
        ]
        if interruption:
            incomplete.append(interruption)
        detail = ", ".join(incomplete) or None
        reply_detail = ""
        if incomplete_replies:
            counts = ", ".join(
                f"{kind}={count}" for kind, count in sorted(incomplete_replies.items())
            )
            reply_detail = f". Incomplete HTTP 200 replies: {counts}"
        if not values:
            missing = f". {detail}" if detail else ""
            raise UpdateFailed(
                f"No supported WSB fields in WEM export "
                f"after {api.export_requests} export calls"
                f"{missing}{reply_detail} ({api.requests_sent} HTTP requests)"
            )
        if detail is not None and detail != self._last_partial_poll:
            _LOGGER.warning(
                "Incomplete WSB WEM poll after %d export calls. "
                "%s (%.1fs)%s (%d HTTP requests)",
                api.export_requests,
                detail,
                self.hass.loop.time() - started,
                reply_detail,
                api.requests_sent,
            )
        self._last_partial_poll = detail
        await self._save_routes(values)
        self.verified_at = verified_at
        return values

    async def _wait_for_export_render(self, delay: float) -> None:
        try:
            async with asyncio.timeout(delay):
                await self._shutdown_started.wait()
        except TimeoutError:
            return
        raise asyncio.CancelledError

    async def _read_reports(
        self,
        get_page: Callable[[str], Awaitable[BeautifulSoup]],
        root: BeautifulSoup | None,
        values: dict[str, int | float | str],
        incomplete_replies: Counter[str],
        started: float,
        *,
        verified_at: dict[str, str],
    ) -> None:
        """Read known pages and retry incomplete reports within the poll budget."""
        retry: list[
            tuple[
                tuple[str, str],
                _ReportRoute,
                _ReportParser,
            ]
        ] = []
        delays = iter(_RENDER_RECOVERY_DELAYS)

        async def read_leaf(
            key: tuple[str, str],
            path: str,
            parse: _ReportParser,
            *,
            known_fields: frozenset[str] | None,
        ) -> dict[str, int | float | str]:
            api = self.api
            _LOGGER.debug(
                "WSB WEM poll %d requests report %s/%s from HTTP slot %d",
                self._poll_number,
                *key,
                api.requests_sent + 1 if api is not None else 0,
            )
            page = await get_page(path)
            # A later retry may supply only some keys from this page.
            received_at = dt_util.utcnow().isoformat()
            current = parse(page)
            verified_at.update(dict.fromkeys(current, received_at))
            if known_fields and (missing := known_fields.difference(values, current)):
                kind = _incomplete_reply_kind(page, bool(current))
                incomplete_replies[kind] += 1
                _LOGGER.debug(
                    "WSB WEM report %s/%s returned %s with %d fields missing (%.1fs into poll)",
                    *key,
                    kind,
                    len(missing),
                    self.hass.loop.time() - started,
                )
                if (
                    api is not None
                    and api.requests_sent < _MAX_HTTP_REQUESTS
                    and (delay := next(delays, None)) is not None
                ):
                    # Wait outside the controller lock so Modbus can keep polling.
                    await self._wait_for_export_render(delay)
            return current

        for first, pages in _REPORT_PAGES:
            section = None
            if root is not None and any(
                (first, second) not in self._routes for second, _ in pages
            ):
                try:
                    parent = _menu(root, first)
                    section = await get_page(parent), parent
                except ValueError as err:
                    _LOGGER.debug(
                        "WSB WEM menu %s unavailable (%s)", first, type(err).__name__
                    )
            for second, parse in pages:
                key = (first, second)
                cached = self._routes.get(key)
                try:
                    if cached is not None:
                        path = cached.path
                    elif section is not None:
                        page, parent = section
                        path = _menu(page, second, parent=parent)
                    else:
                        continue
                    current = await read_leaf(
                        key, path, parse, known_fields=cached.fields if cached else None
                    )
                except ValueError as err:
                    self._routes.pop(key, None)
                    _LOGGER.debug(
                        "WSB WEM menu %s/%s unavailable (%s)",
                        first,
                        second,
                        type(err).__name__,
                    )
                    continue
                if current:
                    fields = frozenset(current)
                    self._routes[key] = _ReportRoute(
                        path, cached.fields | fields if cached else fields
                    )
                    values.update(current)
                if cached is not None and not cached.fields <= current.keys():
                    retry.append((key, cached, parse))

        # Give each incomplete cached report a turn before retrying it again.
        pending = deque(retry)
        while pending:
            key, cached, retry_parser = pending.popleft()
            try:
                current = await read_leaf(
                    key, cached.path, retry_parser, known_fields=cached.fields
                )
            except _HttpBudgetExhausted:
                break
            except ValueError as err:
                _LOGGER.debug(
                    "WSB WEM page retry %s/%s failed (%s)", *key, type(err).__name__
                )
                continue
            if current:
                values.update(current)
                self._routes[key] = _ReportRoute(
                    cached.path, cached.fields | frozenset(current)
                )

            if not cached.fields <= values.keys():
                pending.append((key, cached, retry_parser))
            else:
                _LOGGER.debug(
                    "WSB WEM report %s/%s recovered (%.1fs into poll)",
                    *key,
                    self.hass.loop.time() - started,
                )

        # A successful read replaces its route. Keep an empty route through
        # one poll so discovery cannot take the next poll's retry slots.
        for key, cached, _ in retry:
            if self._routes.get(key) is cached:
                if cached.empty_polls:
                    self._routes.pop(key)
                else:
                    self._routes[key] = replace(cached, empty_polls=1)


@dataclass(frozen=True)
class _VerifiedReading(ExtraStoredData):
    """Native value and source metadata saved by HA across restarts."""

    value: int | float | str
    verified_at: str
    source: str

    def as_dict(self) -> dict[str, int | float | str]:
        """Serialize the last successful reading."""
        return {
            "value": self.value,
            "verified_at": self.verified_at,
            "source": self.source,
        }


class WsbWebifOverview(SensorEntity):
    """Show confirmed readings separately from the statistical entities."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "wem_overview"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["waiting", "current", "stale"]
    _unrecorded_attributes = frozenset({"wem_readings"})

    def __init__(self, entry: MyConfigEntry) -> None:
        """Use one display entity per controller, without a second poller."""
        identity = entity_identity(entry)
        self._attr_unique_id = f"{identity}_wem_overview"
        self.entity_id = "sensor.weishaupt_wem_overview"
        self._attr_device_info = DeviceInfo(
            identifiers={(CONST.DOMAIN, f"{identity}_heat_pump")},
            translation_key="dev_heat_pump",
            manufacturer="Weishaupt",
        )
        self._rows: dict[str, dict[str, str | int | float | bool]] = {}
        self._pending: asyncio.Handle | None = None
        self._active = False

    async def async_added_to_hass(self) -> None:
        """Include rows restored before or after this entity was registered."""
        self._active = True

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the pending write on reload."""
        self._active = False
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None

    @callback
    def update_row(
        self, field: WsbField, reading: _VerifiedReading, *, stale: bool
    ) -> None:
        """Coalesce the synchronous field callbacks into one display update."""
        row: dict[str, str | int | float | bool] = {
            "value": reading.value,
            "unit": field.unit or "",
            "wem_stale": stale,
        }
        if stale:
            row["wem_last_verified"] = reading.verified_at
        if self._rows.get(field.key) == row:
            return
        self._rows[field.key] = row
        if self._active and self._pending is None:
            self._pending = self.hass.loop.call_soon(self._publish)

    @callback
    def _publish(self) -> None:
        self._pending = None
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        """The overview itself never supplies a numeric sample."""
        if not self._rows:
            return "waiting"
        if any(row["wem_stale"] for row in self._rows.values()):
            return "stale"
        return "current"

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Do not mutate a previously published HA state."""
        return {"wem_readings": self._rows.copy()}


class WsbWebifSensor(
    CoordinatorEntity[WsbWebifCoordinator], SensorEntity, RestoreEntity
):
    """A confirmed WEM field in its existing Weishaupt device group."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WsbWebifCoordinator,
        entry: MyConfigEntry,
        field: WsbField,
        overview: WsbWebifOverview,
    ) -> None:
        """Set up the sensor and its historical identity."""
        super().__init__(coordinator)
        self.field = field
        self._overview = overview
        self._verified_reading: _VerifiedReading | None = None
        self._source = sha256(entry.data[CONF.HOST].encode()).hexdigest()
        identity = entity_identity(entry)
        self._attr_unique_id = f"{identity}_{field.report}_{field.key}"
        self._attr_translation_key = f"{field.report}_{field.key}"
        self._attr_native_unit_of_measurement = field.unit
        if field.choices:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = [key for _, key in field.choices]
        else:
            self._attr_device_class = field.device_class
            self._attr_state_class = field.state_class
        if field.text_pattern is not None:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if field.unit == UnitOfTime.HOURS:
            self._attr_device_class = SensorDeviceClass.DURATION
            # The stable sensor recorded hourly statistics as measurements.
            # Preserve that contract across the change of data source.
            self._attr_suggested_display_precision = 0
        self._attr_device_info = DeviceInfo(
            identifiers={(CONST.DOMAIN, f"{identity}_{field.report}")},
            translation_key=f"dev_{field.report}",
            manufacturer="Weishaupt",
        )

    async def async_added_to_hass(self) -> None:
        """Restore the last valid value before the initial WEM poll."""
        if (extra := await self.async_get_last_extra_data()) is not None:
            saved = extra.as_dict()
            value = saved.get("value")
            verified_at = saved.get("verified_at")
            if (
                saved.get("source") == self._source
                and isinstance(verified_at, str)
                and self._valid_confirmation_time(verified_at)
                and isinstance(value, (int, float, str))
                and self._valid_restored_value(value)
            ):
                self._verified_reading = _VerifiedReading(
                    value, verified_at, self._source
                )
        self._remember_current_reading()
        await super().async_added_to_hass()

    @staticmethod
    def _valid_confirmation_time(value: str) -> bool:
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            return False
        return timestamp.tzinfo is not None

    def _valid_restored_value(self, value: object) -> bool:
        if self.field.choices:
            return value in (self._attr_options or ())
        if self.field.text_pattern is not None:
            return isinstance(value, str) and bool(
                re.fullmatch(self.field.text_pattern, value)
            )
        return type(value) is int or (isinstance(value, float) and math.isfinite(value))

    @property
    def _current_reading(self) -> int | float | str | None:
        if (
            self.coordinator.last_update_success
            and self.field.key in self.coordinator.verified_at
        ):
            return (self.coordinator.data or {}).get(self.field.key)
        return None

    def _remember_current_reading(self) -> None:
        value = self._current_reading
        if value is not None:
            verified_at = self.coordinator.verified_at[self.field.key]
            self._verified_reading = _VerifiedReading(value, verified_at, self._source)
        if self._verified_reading is not None:
            self._overview.update_row(
                self.field, self._verified_reading, stale=value is None
            )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Remember fresh data before HA writes the entity state."""
        self._remember_current_reading()
        super()._handle_coordinator_update()

    @property
    def available(self) -> bool:
        """Expose only values confirmed by the most recent completed poll."""
        return self._current_reading is not None

    @property
    def native_value(self) -> int | float | str | None:
        """Never feed a held display value to Recorder or automations."""
        return self._current_reading

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Preserve the freshness flag on live entities."""
        return {"wem_stale": False}

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """Persist native values independently of Recorder state formatting."""
        return self._verified_reading
