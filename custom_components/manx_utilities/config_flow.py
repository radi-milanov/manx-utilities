"""Set up from the UI with the Manx Utilities email and password."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import uuid4

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import CannotConnect, InvalidAuth, ManxUtilitiesApi
from .const import (
    CONF_COST_RESOURCE,
    CONF_ENTITY_ID,
    CONF_KWH_RESOURCE,
    CONF_STATS_KEY,
    DOMAIN,
)
from .discovery import Meter, discover_meters

PASSWORD_FIELD = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): PASSWORD_FIELD,
    }
)


class ManxUtilitiesConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._username = ""
        self._password = ""  # nosec B105
        self._meters: dict[str, Meter] = {}

    def _statistics_key(self) -> str:
        """"" for the first account (keeps the original Energy statistics ids), else a new key."""
        if not any(
            not e.data.get(CONF_STATS_KEY) for e in self._async_current_entries(include_ignore=False)
        ):
            return ""
        return f"acc{uuid4().hex[:6]}"

    def _create(self, meter: Meter) -> ConfigFlowResult:
        return self.async_create_entry(
            title="Manx Utilities",
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_KWH_RESOURCE: meter.kwh_id,
                CONF_COST_RESOURCE: meter.cost_id,
                CONF_ENTITY_ID: meter.entity_id,
                CONF_STATS_KEY: self._statistics_key(),
            },
        )

    async def _check(self, username: str, password: str) -> str | None:
        api = ManxUtilitiesApi(async_get_clientsession(self.hass), username, password)
        try:
            await api.login()
        except InvalidAuth:
            return "invalid_auth"
        except CannotConnect:
            return "cannot_connect"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            await self.async_set_unique_id(username.lower())
            self._abort_if_unique_id_configured()
            api = ManxUtilitiesApi(
                async_get_clientsession(self.hass), username, user_input[CONF_PASSWORD]
            )
            try:
                meters = await discover_meters(api)
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                self._username = username
                self._password = user_input[CONF_PASSWORD]
                self._meters = {m.entity_id: m for m in meters}
                if not meters:
                    errors["base"] = "no_meter"
                elif len(meters) == 1:
                    return self._create(meters[0])
                else:
                    return await self.async_step_meter()
        return self.async_show_form(step_id="user", data_schema=USER_SCHEMA, errors=errors)

    async def async_step_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Several meters on the account: choose which one to track."""
        if user_input is not None:
            return self._create(self._meters[user_input["meter"]])
        options = [
            SelectOptionDict(value=m.entity_id, label=m.name) for m in self._meters.values()
        ]
        return self.async_show_form(
            step_id="meter",
            data_schema=vol.Schema(
                {vol.Required("meter"): SelectSelector(SelectSelectorConfig(options=options))}
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the password without waiting for it to stop working."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            if error := await self._check(entry.data[CONF_USERNAME], user_input[CONF_PASSWORD]):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_FIELD}),
            errors=errors,
            description_placeholders={"username": entry.data[CONF_USERNAME]},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            if error := await self._check(entry.data[CONF_USERNAME], user_input[CONF_PASSWORD]):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_FIELD}),
            errors=errors,
            description_placeholders={"username": entry.data[CONF_USERNAME]},
        )
