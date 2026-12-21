"""Weishaupt IO register models."""

from modbus_connection.exceptions import GatewayPathUnavailableError
from modbus_connection.model import gauge, integer

from .component import WeishauptComponent


class _CommonIOInput(WeishauptComponent):
    """Input registers shared by the WSB and generic profiles."""

    register_space = "input"

    sg_ready_1 = integer(35101)
    """SG-Ready input 1."""

    sg_ready_2 = integer(35102)
    """SG-Ready input 2."""

    output_h1_2 = integer(35103)
    """H1.2 FormatSensor input."""

    output_h1_3 = integer(35104)
    """H1.3 FormatSensor input."""

    input_de1 = gauge(
        35107,
        1,
        unit=None,
    )
    """DE1 input status."""

    input_de2 = gauge(
        35108,
        1,
        unit=None,
    )
    """DE2 input status."""


class WsbIOInput(_CommonIOInput):
    """Read independent one-word WSB signals even if one path is unavailable."""

    gateway_errors: dict[str, GatewayPathUnavailableError]

    async def async_update(self, *, notify: bool = True) -> None:
        """Keep the normal six reads. Retry missing fields on the next poll."""
        values = {}
        errors = {}
        for name, resolved in self.resolved_fields.items():
            try:
                words = await self.modbus_unit.read_input_registers(
                    resolved.address, resolved.count
                )
            except GatewayPathUnavailableError as err:
                errors[name] = err
                continue
            values[name] = resolved.field.decode(words)

        # Publish a complete snapshot to the component's register descriptors.
        # Removing failed fields also clears their values from a previous poll.
        self._values.clear()
        self._values.update(values)
        self.gateway_errors = errors
        if errors and not values:
            raise next(iter(errors.values()))
        if notify:
            self.notify()


class IOInput(_CommonIOInput):
    """Weishaupt IO inputs including optional inputs H1.4 and H1.5."""

    output_h1_4 = integer(35105)
    """H1.4 FormatSensor input."""

    output_h1_5 = integer(35106)
    """H1.5 FormatSensor input."""


class IOConfig(WeishauptComponent):
    """Weishaupt IO configuration registers."""

    register_space = "holding"

    sg_ready_1 = integer(
        45101,
        writable=True,
    )
    """SG-Ready input 1 configuration."""

    sg_ready_2 = integer(
        45102,
        writable=True,
    )
    """SG-Ready input 2 configuration."""

    output_h1_2 = integer(
        45103,
        writable=True,
    )
    """H1.2 output configuration."""

    output_h1_3 = integer(
        45104,
        writable=True,
    )
    """H1.3 output configuration."""

    output_h1_4 = integer(
        45105,
        writable=True,
    )
    """H1.4 output configuration."""

    output_h1_5 = integer(
        45106,
        writable=True,
    )
    """H1.5 output configuration."""

    input_de1 = integer(
        45107,
        writable=True,
    )
    """DE1 input configuration."""

    input_de2 = integer(
        45108,
        writable=True,
    )
    """DE2 input configuration."""
