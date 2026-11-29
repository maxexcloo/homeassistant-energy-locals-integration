"""Constants for the Energy Locals integration."""

from zoneinfo import ZoneInfo

from homeassistant.const import Platform
from homeassistant.util.hass_dict import HassKey

DOMAIN = "energy_locals"
NAME = "Energy Locals"
PLATFORMS = [Platform.BUTTON, Platform.SENSOR]

CONF_ACCOUNT = "account_id"
CONF_PRICE_SUPPLY_DOLLARS = "supply_price_dollars"
CONF_PRICE_USAGE_DOLLARS = "usage_price_dollars"
CONF_REBUILD_PENDING = "rebuild_pending"
CONF_START_DATE = "start_date"
CONF_TARIFF_EFFECTIVE_DATE = "tariff_effective_date"
CONF_TARIFFS = "tariffs"

DATA_RETRY_DEADLINES: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_retry_deadlines")

DEFAULT_PRICE_SUPPLY_DOLLARS = 0.94
DEFAULT_PRICE_USAGE_DOLLARS = 0.359

TZ_SYDNEY = ZoneInfo("Australia/Sydney")


def entry_title(account_id: str) -> str:
    """Return the config entry and device title for a utility account."""
    return f"{NAME} ({account_id})"
