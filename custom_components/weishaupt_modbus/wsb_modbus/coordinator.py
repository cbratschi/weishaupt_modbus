"""The Update Coordinator for the ModbusItems."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, override

from custom_components.weishaupt_modbus.const import CONST
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .descriptions.stats import DAILY_SNAPSHOTS
from .weishaupt_modbus_client.model.device import Weishaupt

_LOGGER = logging.getLogger(__name__)


if TYPE_CHECKING:
    from modbus_connection.model import UpdateReport
else:
    try:
        from modbus_connection.model import UpdateReport
    except ImportError:  # pragma: no cover
        from .weishaupt_modbus_client.model.modbus_connection_device import UpdateReport

        _LOGGER.debug("Using local Device/UpdateReport compatibility implementation")


class WeishauptCoordinator(DataUpdateCoordinator[UpdateReport]):
    """Coordinate updates for a Weishaupt device."""

    def __init__(
        self,
        hass: HomeAssistant,
        device: Weishaupt,
        mcu_lock: asyncio.Lock,
        *,
        config_entry: ConfigEntry | None = None,
        update_interval: timedelta = CONST.SCAN_INTERVAL,
    ) -> None:
        """Initialize the Weishaupt coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Weishaupt",
            config_entry=config_entry,
            update_interval=update_interval,
        )
        self.device = device
        self._mcu_lock = mcu_lock
        self.failed_reports: dict[str, str] = {}
        self.statistics_day: datetime | None = None
        self.yesterday: dict[str, float | str | None] = {}

    async def async_write_setting[Setting: (float, int)](
        self, setter: Callable[[Weishaupt, Setting], Awaitable[None]], value: Setting
    ) -> None:
        """Serialize setting writes with polling and refresh after success."""
        async with self._mcu_lock:
            # A write queued behind a poll must honour a lock set while waiting.
            if (
                self.config_entry is not None
                and self.config_entry.runtime_data.write_enabled is not True
            ):
                raise ServiceValidationError(
                    translation_domain=CONST.DOMAIN, translation_key="write_disabled"
                )
            await setter(self.device, value)
        await self.async_request_refresh()

    @override
    async def _async_update_data(self) -> UpdateReport:
        """Update the Weishaupt device."""
        async with self._mcu_lock:
            started = dt_util.now()
            report = await self.device.async_update()
            if "statistics" in report.updated:
                self._capture_yesterday(started)

        failed = {name: type(error).__name__ for name, error in report.failed.items()}
        changed = failed != self.failed_reports
        self.failed_reports = failed
        if failed and not report.updated:
            raise UpdateFailed("No Weishaupt Modbus reports returned data")

        if failed and changed:
            _LOGGER.warning(
                "Failed to update Weishaupt reports: %s",
                ", ".join(
                    f"{name}: {category}" for name, category in sorted(failed.items())
                ),
            )
        elif changed:
            _LOGGER.info("All Weishaupt Modbus reports recovered")

        return report

    def _capture_yesterday(self, started: datetime) -> None:
        """Pair the seven readings with the local day on which they are published."""
        day = dt_util.start_of_local_day()
        # The controller was observed rolling over about 30 s after HA midnight.
        # Keep the preceding pair through the transition or a straddling poll.
        if started < day + timedelta(minutes=1):
            return
        if self.statistics_day is not None and day < self.statistics_day:
            return
        self.yesterday = {
            desc.key: desc.value_fn(self.device) for desc in DAILY_SNAPSHOTS
        }
        self.statistics_day = day
