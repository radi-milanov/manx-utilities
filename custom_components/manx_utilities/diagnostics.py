"""Diagnostics download with the account details removed."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_COST_RESOURCE, CONF_ENTITY_ID, CONF_KWH_RESOURCE
from .coordinator import ManxUtilitiesCoordinator

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_KWH_RESOURCE,
    CONF_COST_RESOURCE,
    CONF_ENTITY_ID,
    "unique_id",
    "title",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    coordinator: ManxUtilitiesCoordinator = entry.runtime_data
    data = coordinator.data or {}
    return {
        "entry": async_redact_data(
            {"data": dict(entry.data), "unique_id": entry.unique_id, "title": entry.title},
            TO_REDACT,
        ),
        "statistic_ids": [coordinator.stat_kwh, coordinator.stat_cost],
        "last_update_success": coordinator.last_update_success,
        "update_interval_minutes": (
            coordinator.update_interval.total_seconds() / 60 if coordinator.update_interval else None
        ),
        "has_balance": coordinator.has_balance,
        "data_up_to": data.get("data_up_to"),
        "last_poll": data.get("last_poll"),
        "values": {
            k: v
            for k, v in data.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        },
    }
