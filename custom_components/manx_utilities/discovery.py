"""Find the electricity kWh and cost series on an account."""

from __future__ import annotations

from dataclasses import dataclass

from .api import ManxUtilitiesApi
from .const import CLASSIFIER_COST, CLASSIFIER_KWH


@dataclass(frozen=True)
class Meter:
    """One electricity meter with both of the series the integration needs."""

    entity_id: str
    name: str
    kwh_id: str
    cost_id: str


async def discover_meters(api: ManxUtilitiesApi) -> list[Meter]:
    """Every active meter that has both a consumption and a cost series."""
    meters: list[Meter] = []
    for entity in await api.virtual_entities():
        entity_id = entity.get("veId")
        if not entity_id or entity.get("active") is False:
            continue
        by_class = {
            r.get("classifier"): r.get("resourceId")
            for r in await api.virtual_entity_resources(str(entity_id))
            if r.get("active", True)
        }
        kwh, cost = by_class.get(CLASSIFIER_KWH), by_class.get(CLASSIFIER_COST)
        if kwh and cost:
            meters.append(
                Meter(str(entity_id), str(entity.get("name") or "Electricity"), str(kwh), str(cost))
            )
    return meters
