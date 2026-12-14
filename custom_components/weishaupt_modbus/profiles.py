"""Model-specific operation maps and verified controller capabilities."""

from collections.abc import Mapping
from typing import Any

from .const import CONF

UNKNOWN = "unknown"
AUTO = "auto"
LEGACY_WSB = "legacy_wsb"
WSB_8 = "WSB 8-A-RME-AI"
CPU_52_R14 = "WWP-CPU COM V5.2 R14"

# Match the full model. The outdoor unit designation alone is ambiguous.
# Keep the original WSB 8 and generic WBB files available as manual choices.
WSB_MODELS = {
    "WSB 6-A-RME-AI": "weishaupt_wsb6_kennfeld.json",
    WSB_8: "weishaupt_wsb8_armea_kennfeld.json",
    "WSB 10-A-RME-AI": None,
    "WSB 12-A-RMD-AI": "weishaupt_wsb12_kennfeld.json",
    "WSB 15-A-RMD-AI": "weishaupt_wsb15_armd_kennfeld.json",
    "WSB 18-A-RMD-AI": None,
}
WBB_MODELS = {
    "WBB 12": "weishaupt_wbb12_kennfeld.json",
    "WBB 20": "weishaupt_wbb20_kennfeld.json",
}
MODEL_CURVES = {**WSB_MODELS, **WBB_MODELS}


def selected_model(data: Mapping[str, Any]) -> str:
    """Preserve pre-selection profiles without guessing a model from a filename."""
    if CONF.MODEL in data:
        return data[CONF.MODEL]
    return LEGACY_WSB if data.get(CONF.WSB_READ_ONLY) else UNKNOWN


def use_wsb_profile(data: Mapping[str, Any]) -> bool:
    """Select the same register layout for polling and entity descriptions."""
    model = selected_model(data)
    return model == LEGACY_WSB or model in WSB_MODELS


def has_wsb_pump_settings(data: Mapping[str, Any]) -> bool:
    """Limit the 43103–43105 layout to the verified pair and existing WSB entries."""
    model = selected_model(data)
    return model == LEGACY_WSB or (
        model == WSB_8 and data.get(CONF.FIRMWARE) == CPU_52_R14
    )


def kennfeld_file(data: Mapping[str, Any]) -> str | None:
    """Keep manual selections, including files saved by older versions."""
    choice = data.get(CONF.KENNFELD_FILE)
    if choice and choice != AUTO:
        return choice
    return MODEL_CURVES.get(selected_model(data))
