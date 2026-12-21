"""Weishaupt device model."""

from collections.abc import Iterable
import logging
from typing import TYPE_CHECKING, Any

from modbus_connection.model import ComponentGroup

from .domestic_hot_water import DomesticHotWaterConfig, DomesticHotWaterInput
from .heat_pump import HeatPumpConfig, HeatPumpInput, WsbPumpSettings
from .heating_circuit import (
    HeatingCircuitConfigs,
    HeatingCircuitInput,
    HeatingCircuitInputs,
)
from .io import IOConfig, IOInput, WsbIOInput
from .second_heat_source import SecondHeatSourceConfig, SecondHeatSourceInput
from .stats import StatisticsInput
from .system import SystemConfig, SystemStatus

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from modbus_connection.model import Device, UpdateReport
else:
    try:
        from modbus_connection.model import Device, UpdateReport
    except ImportError:  # pragma: no cover
        from .modbus_connection_device import Device, UpdateReport

        _LOGGER.warning("Using local Device/UpdateReport compatibility implementation")

# READINGS = (
#    "system",
#    "heat_pump",
#    "heating_circuit",
#    "heating_circuit2",
#    "heating_circuit3",
#    "heating_circuit4",
#    "domestic_hot_water",
#    "second_heat_source",
#    "statistics",
# "heating_circuit_configs",
# )


class Weishaupt(Device):
    """Weishaupt WBB device reached through a ModbusUnit."""

    def __init__(
        self, unit: Any, readings: Iterable[str], *, wsb_read_only: bool = False
    ) -> None:
        """__init__ ."""
        super().__init__(unit)
        self._readings = readings
        self.system_config = SystemConfig(unit)
        self.system_input = SystemStatus(unit)
        self.system: ComponentGroup | SystemStatus = ComponentGroup(
            unit,
            [self.system_config, self.system_input],
        )

        self.heat_pump_config = HeatPumpConfig(unit)
        self.heat_pump_input = HeatPumpInput(unit)
        self.heat_pump: ComponentGroup | HeatPumpInput = ComponentGroup(
            unit,
            [self.heat_pump_config, self.heat_pump_input],
        )

        self.heating_circuit_configs = HeatingCircuitConfigs(unit)
        self.heating_circuit_inputs = HeatingCircuitInputs(unit)

        self.heating_circuit_config = self.heating_circuit_configs.heating_circuits[0]
        self.heating_circuit_input = self.heating_circuit_inputs.heating_circuits[0]

        self.heating_circuit: ComponentGroup | HeatingCircuitInput = ComponentGroup(
            unit,
            [
                self.heating_circuit_config,
                self.heating_circuit_input,
            ],
        )
        self.heating_circuit_config2 = self.heating_circuit_configs.heating_circuits[1]
        self.heating_circuit_input2 = self.heating_circuit_inputs.heating_circuits[1]

        self.heating_circuit2: ComponentGroup | HeatingCircuitInput = ComponentGroup(
            unit,
            [
                self.heating_circuit_config2,
                self.heating_circuit_input2,
            ],
        )

        self.heating_circuit_config3 = self.heating_circuit_configs.heating_circuits[2]
        self.heating_circuit_input3 = self.heating_circuit_inputs.heating_circuits[2]

        self.heating_circuit3: ComponentGroup | HeatingCircuitInput = ComponentGroup(
            unit,
            [
                self.heating_circuit_config3,
                self.heating_circuit_input3,
            ],
        )

        self.heating_circuit_config4 = self.heating_circuit_configs.heating_circuits[3]
        self.heating_circuit_input4 = self.heating_circuit_inputs.heating_circuits[3]

        self.heating_circuit4: ComponentGroup | HeatingCircuitInput = ComponentGroup(
            unit,
            [
                self.heating_circuit_config4,
                self.heating_circuit_input4,
            ],
        )

        self.heating_circuit_config5 = self.heating_circuit_configs.heating_circuits[4]
        self.heating_circuit_input5 = self.heating_circuit_inputs.heating_circuits[4]

        self.heating_circuit5: ComponentGroup | HeatingCircuitInput = ComponentGroup(
            unit,
            [
                self.heating_circuit_config5,
                self.heating_circuit_input5,
            ],
        )

        self.domestic_hot_water_config = DomesticHotWaterConfig(unit)
        self.domestic_hot_water_input = DomesticHotWaterInput(unit)

        self.domestic_hot_water: ComponentGroup | DomesticHotWaterInput = (
            ComponentGroup(
                unit,
                [
                    self.domestic_hot_water_config,
                    self.domestic_hot_water_input,
                ],
            )
        )

        self.second_heat_source_config = SecondHeatSourceConfig(unit)
        self.second_heat_source_input = SecondHeatSourceInput(unit)

        self.second_heat_source: ComponentGroup | SecondHeatSourceInput = (
            ComponentGroup(
                unit,
                [
                    self.second_heat_source_config,
                    self.second_heat_source_input,
                ],
            )
        )

        self.statistics_input = StatisticsInput(unit)

        self.statistics = ComponentGroup(
            unit,
            [self.statistics_input],
        )

        self.io_config = IOConfig(unit)
        self.io_input = WsbIOInput(unit) if wsb_read_only else IOInput(unit)

        self.io: ComponentGroup | IOInput | WsbIOInput = ComponentGroup(
            unit,
            [
                self.io_config,
                self.io_input,
            ],
        )

        if wsb_read_only:
            # Keep configuration reads independent of measured values.
            self.wsb_system_settings = self.system_config
            self.wsb_heating_circuit_settings = self.heating_circuit_config
            self.wsb_hot_water_settings = self.domestic_hot_water_config
            self.wsb_pump_settings = WsbPumpSettings(unit)
            self.system = self.system_input
            self.heat_pump = self.heat_pump_input
            self.heating_circuit = self.heating_circuit_input
            self.heating_circuit2 = self.heating_circuit_input2
            self.heating_circuit3 = self.heating_circuit_input3
            self.heating_circuit4 = self.heating_circuit_input4
            self.heating_circuit5 = self.heating_circuit_input5
            self.domestic_hot_water = self.domestic_hot_water_input
            self.second_heat_source = self.second_heat_source_input
            self.io = self.io_input

    async def async_update(self) -> UpdateReport:
        """Refresh all device data."""
        report = await self.async_poll(self._readings)
        if "io" in report.updated and isinstance(self.io_input, WsbIOInput):
            for field, error in self.io_input.gateway_errors.items():
                report.failed[f"io.{field}"] = error
        return report
