"""Manx Utilities smart meter: sensors plus exact-hour energy statistics."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from .api import CannotConnect, InvalidAuth, ManxUtilitiesApi
from .const import CONF_COST_RESOURCE, CONF_ENTITY_ID, CONF_KWH_RESOURCE, DOMAIN
from .coordinator import ManxUtilitiesCoordinator
from .discovery import discover_meters

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_BACKFILL = "backfill"
BACKFILL_SCHEMA = vol.Schema({vol.Optional("start_date"): cv.date})

type ManxConfigEntry = ConfigEntry[ManxUtilitiesCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the history import action."""

    async def handle_backfill(call: ServiceCall) -> None:
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError("Manx Utilities is not set up")
        start = call.data.get("start_date")
        for entry in entries:
            coordinator: ManxUtilitiesCoordinator = entry.runtime_data
            if coordinator.backfill_running:
                raise ServiceValidationError("A history import is already running")
            await coordinator.backfill_range(start)  # fail now if there is nothing to do
            entry.async_create_background_task(
                hass, _run_backfill(hass, coordinator, start), f"{DOMAIN}_backfill"
            )

    # rewrites Energy statistics and makes many requests to the utility: administrators only
    async_register_admin_service(
        hass, DOMAIN, SERVICE_BACKFILL, handle_backfill, schema=BACKFILL_SCHEMA
    )
    return True


async def _run_backfill(hass: HomeAssistant, coordinator: ManxUtilitiesCoordinator, start) -> None:
    notification_id = f"{DOMAIN}_backfill_{coordinator.config_entry.entry_id}"
    title = "Manx Utilities history import"
    persistent_notification.async_create(
        hass,
        "Started. This reads your meter history in small pieces and can take a few minutes.",
        title=title,
        notification_id=notification_id,
    )
    try:
        result = await coordinator.async_backfill(start)
    except Exception as err:  # noqa: BLE001 - tell the user instead of failing silently
        _LOGGER.exception("History import failed")
        persistent_notification.async_create(
            hass,
            f"The import stopped: {err}. Nothing was changed. You can run it again.",
            title=title,
            notification_id=notification_id,
        )
        return
    if result["standing_from"]:
        standing = f"The standing charge is included from {result['standing_from']}."
        if result["derived_months"]:
            standing += (
                f" For {result['derived_months']} months before your tariff dates it was worked "
                "out from the app's monthly totals."
            )
        else:
            standing += " Earlier days have the energy cost only."
        if result["skipped_months"]:
            standing += (
                " Left without it because the monthly figure was missing or looked wrong: "
                + ", ".join(result["skipped_months"])
                + "."
            )
    else:
        standing = "No standing charge was added (no tariff dates or monthly totals were available)."
    persistent_notification.async_create(
        hass,
        f"Imported {result['from']} to {result['to']}: {result['kwh']} kWh and "
        f"£{result['cost']} in total. {standing}",
        title=title,
        notification_id=notification_id,
    )
    await coordinator.async_request_refresh()


async def async_setup_entry(hass: HomeAssistant, entry: ManxConfigEntry) -> bool:
    if entry.title == entry.data.get(CONF_USERNAME):  # older installs showed the email address
        hass.config_entries.async_update_entry(entry, title="Manx Utilities")
    api = ManxUtilitiesApi(
        async_get_clientsession(hass),
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
    )

    kwh_id = entry.data.get(CONF_KWH_RESOURCE)
    cost_id = entry.data.get(CONF_COST_RESOURCE)
    entity_id = entry.data.get(CONF_ENTITY_ID)
    if not (kwh_id and cost_id and entity_id):
        # Set up by an earlier version: find the meter now and remember it
        try:
            meters = await discover_meters(api)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CannotConnect as err:
            raise ConfigEntryNotReady(f"Could not look up the meter: {err}") from err
        if kwh_id:  # keep tracking the meter this install already uses
            meters = [m for m in meters if m.kwh_id == kwh_id]
        if len(meters) != 1:
            raise ConfigEntryError(
                "Expected exactly one matching electricity meter on the account but "
                f"found {len(meters)}. Remove and add the integration again to choose one."
            )
        kwh_id, cost_id, entity_id = meters[0].kwh_id, meters[0].cost_id, meters[0].entity_id
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_KWH_RESOURCE: kwh_id,
                CONF_COST_RESOURCE: cost_id,
                CONF_ENTITY_ID: entity_id,
            },
        )

    coordinator = ManxUtilitiesCoordinator(hass, entry, api, kwh_id, cost_id, entity_id)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ManxConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
