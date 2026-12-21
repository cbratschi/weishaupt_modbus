"""Entity descriptions for the Weishaupt integration."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import TYPE_CHECKING

from custom_components.weishaupt_modbus.wsb_modbus.weishaupt_modbus_client.model.device import (
    Weishaupt,
)

from .params import NumberParams, SensorParams

if TYPE_CHECKING:
    from custom_components.weishaupt_modbus.kennfeld.kennfeld import PowerMap
    from custom_components.weishaupt_modbus.wsb_modbus.coordinator import (
        WeishauptCoordinator,
    )


type CalculatedValue = Callable[[WeishauptCoordinator, PowerMap], float | None]


@dataclass(frozen=True, kw_only=True)
class SensorDescription:
    """Describe a Weishaupt sensor."""

    key: str
    report_name: str
    params: SensorParams
    value_fn: Callable[[Weishaupt], float | str | None]
    calculated_value_fn: CalculatedValue | None = None
    update_report: str | None = None
    translation_key: str | None = None


@dataclass(frozen=True, kw_only=True)
class NumberDescription:
    """Describe a Weishaupt number entity."""

    key: str
    report_name: str
    params: NumberParams
    value_fn: Callable[[Weishaupt], float | None]
    set_value_fn: Callable[[Weishaupt, float], Awaitable[None]]
    update_report: str | None = None


@dataclass(frozen=True, kw_only=True)
class SelectDescription:
    """Describe a Weishaupt select entity."""

    key: str
    report_name: str
    enum: type[IntEnum]
    value_fn: Callable[[Weishaupt], int | None]
    set_value_fn: Callable[[Weishaupt, int], Awaitable[None]]
    update_report: str | None = None


EntityDescription = SensorDescription | NumberDescription | SelectDescription
