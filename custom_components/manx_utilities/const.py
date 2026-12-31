"""Constants for the Manx Utilities integration."""

from datetime import timedelta

DOMAIN = "manx_utilities"

BASE_URL = "https://api.manxutilities.im/api/v0-1"
APP_ID = "8f56d0c3-351b-43aa-bf86-b49dbacd18dc"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"

# Config entry keys for the meter found at sign-in
CONF_KWH_RESOURCE = "kwh_resource_id"
CONF_COST_RESOURCE = "cost_resource_id"
CONF_ENTITY_ID = "virtual_entity_id"

# How the API labels the two series we need
CLASSIFIER_KWH = "electricity.consumption"
CLASSIFIER_COST = "electricity.consumption.cost"

METER_TIMEZONE = "Europe/Isle_of_Man"

UPDATE_INTERVAL = timedelta(minutes=15)
LOOKBACK_DAYS = 3  # days before today that are re-read on every poll

# Long-term statistics. The first account keeps the ids the Energy dashboard already uses;
# any further account gets its own pair, so two meters never overwrite each other.
STAT_KWH = f"{DOMAIN}:grid_kwh"
STAT_COST = f"{DOMAIN}:grid_cost"
CONF_STATS_KEY = "statistics_key"  # "" or missing = the original ids


def statistic_ids(key: str | None) -> tuple[str, str]:
    """(kWh id, cost id) for an entry; an empty key means the original ids."""
    if not key:
        return STAT_KWH, STAT_COST
    return f"{DOMAIN}:{key}_grid_kwh", f"{DOMAIN}:{key}_grid_cost"


STALE_AFTER = timedelta(hours=6)  # readings older than this count as delayed

# One-off history import
BACKFILL_DEFAULT_START = (2023, 3, 1)  # the meter was set up in March 2023
BACKFILL_PLANS = (("PT1H", 7), ("PT30M", 4))  # (reading period, days per request)

CATCHUP_MAX_DAYS = 60  # longest gap filled automatically after an outage
BACKFILL_MIN_START = (2020, 1, 1)  # no smart-meter history exists before this
