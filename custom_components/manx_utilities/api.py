"""Small async client for the Manx Utilities smart meter API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import aiohttp

from .const import APP_ID, BASE_URL, USER_AGENT

TIMEOUT = aiohttp.ClientTimeout(total=30)


class ManxUtilitiesError(Exception):
    """Base error."""


class CannotConnect(ManxUtilitiesError):
    """The API could not be reached or returned a server error."""


class InvalidAuth(ManxUtilitiesError):
    """The username or password was rejected."""


class ManxUtilitiesApi:
    """Logs in and reads half-hourly readings and the tariff."""

    def __init__(
        self, session: aiohttp.ClientSession, username: str, password: str
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._token: str | None = None

    async def login(self) -> None:
        """Get a fresh token."""
        try:
            async with self._session.post(
                f"{BASE_URL}/auth",
                json={
                    "username": self._username,
                    "password": self._password,
                    "applicationId": APP_ID,
                },
                headers={
                    "applicationId": APP_ID,
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
                timeout=TIMEOUT,
                allow_redirects=False,  # never send the password to another address
            ) as resp:
                if 300 <= resp.status < 400:
                    raise CannotConnect("Unexpected redirect from the login service")
                if resp.status in (400, 401, 403):
                    raise InvalidAuth("Login rejected")
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err)) from err
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise InvalidAuth("No token in login response")
        self._token = token

    async def _get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        """GET with one automatic re-login if the token has gone stale."""
        if not self._token:
            await self.login()
        for attempt in (1, 2):
            try:
                async with self._session.get(
                    f"{BASE_URL}{path}",
                    params=params,
                    headers={
                        "applicationId": APP_ID,
                        "token": self._token or "",
                        "User-Agent": USER_AGENT,
                        "Accept": "application/json",
                    },
                    timeout=TIMEOUT,
                    allow_redirects=False,  # never send the token to another address
                ) as resp:
                    if 300 <= resp.status < 400:
                        raise CannotConnect("Unexpected redirect from the service")
                    if resp.status in (401, 403) and attempt == 1:
                        await self.login()
                        continue
                    if resp.status in (401, 403):
                        raise InvalidAuth("Token rejected")
                    resp.raise_for_status()
                    return await resp.json(content_type=None)
            except aiohttp.ClientResponseError as err:
                if err.status < 500:
                    # a rejected request (e.g. 400): logging in again won't change it
                    raise CannotConnect(str(err)) from err
                if attempt == 1:
                    await self.login()
                    continue
                raise CannotConnect(str(err)) from err
            except (aiohttp.ClientError, TimeoutError) as err:
                if attempt == 1:
                    await self.login()
                    continue
                raise CannotConnect(str(err)) from err
        raise CannotConnect("Unreachable")

    async def readings(
        self, resource_id: str, start: str, end: str, period: str = "PT30M"
    ) -> list[list[Any]]:
        """Readings per period (default half-hourly); start/end are local times."""
        data = await self._get_json(
            f"/resource/{resource_id}/readings",
            {"from": start, "to": end, "period": period, "function": "sum"},
        )
        rows = data.get("data") if isinstance(data, dict) else None
        return rows or []

    async def tariff(self, resource_id: str) -> list[dict[str, Any]]:
        """Tariff periods for a cost resource (rates are in pence)."""
        data = await self._get_json(f"/resource/{resource_id}/tariff")
        rows = data.get("data") if isinstance(data, dict) else None
        return [r for r in (rows or []) if isinstance(r, dict)]

    async def virtual_entities(self) -> list[dict[str, Any]]:
        """The meters (virtual entities) on the account."""
        data = await self._get_json("/manx/virtual-entity")
        rows = data if isinstance(data, list) else (data or {}).get("data")
        return [r for r in (rows or []) if isinstance(r, dict)]

    async def virtual_entity_resources(self, entity_id: str) -> list[dict[str, Any]]:
        """The series (kWh, cost, ...) of one meter, each with its classifier."""
        data = await self._get_json(f"/virtualentity/{quote(entity_id, safe='')}/resources")
        rows = data.get("resources") if isinstance(data, dict) else None
        return [r for r in (rows or []) if isinstance(r, dict)]

    async def balance(self, entity_id: str) -> dict[str, Any]:
        """Prepayment credit: {"balance": 13.83, "displayBalance": "£13.83 CR", ...}."""
        data = await self._get_json(
            f"/manx/app/transaction/ve/{quote(entity_id, safe='')}/balance"
        )
        return data if isinstance(data, dict) else {}
