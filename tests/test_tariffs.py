"""Tests for effective-dated tariff handling."""

import datetime

import pytest

from custom_components.energy_locals.const import CONF_PRICE_USAGE_DOLLARS
from custom_components.energy_locals.tariffs import (
    TARIFF_EFFECTIVE_FROM,
    tariff_for_date,
    upsert_tariff,
)


def test_non_finite_prices_are_rejected():
    with pytest.raises(ValueError):
        upsert_tariff([], "2026-01-10", float("inf"), 0.82)


def test_tariff_boundary_uses_local_calendar_date():
    tariffs = upsert_tariff([], "2026-01-01", 0.31, 0.82)
    tariffs = upsert_tariff(tariffs, "2026-08-01", 0.37, 1.05)

    july = tariff_for_date(tariffs, datetime.date(2026, 7, 31))
    august = tariff_for_date(tariffs, datetime.date(2026, 8, 1))
    assert july[CONF_PRICE_USAGE_DOLLARS] == 0.31
    assert august[CONF_PRICE_USAGE_DOLLARS] == 0.37


def test_upsert_replaces_same_date_and_sorts():
    tariffs = upsert_tariff([], "2026-08-01", 0.37, 1.05)
    tariffs = upsert_tariff(tariffs, "2026-01-01", 0.31, 0.82)
    tariffs = upsert_tariff(tariffs, "2026-08-01", 0.39, 1.07)

    assert [item[TARIFF_EFFECTIVE_FROM] for item in tariffs] == [
        "2026-01-01",
        "2026-08-01",
    ]
    assert tariffs[-1][CONF_PRICE_USAGE_DOLLARS] == 0.39


def test_no_tariff_before_first_period_is_rejected():
    tariffs = upsert_tariff([], "2026-08-01", 0.37, 1.05)

    with pytest.raises(ValueError):
        tariff_for_date(tariffs, datetime.date(2026, 7, 31))
