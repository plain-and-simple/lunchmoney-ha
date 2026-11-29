"""Tests for the benefit sensors, end to end through Home Assistant."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.lunchmoney.const import API_BASE_V2, BENEFITS_FILE, DOMAIN
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

# "Penny's Visa" is Plaid account 119805 in the captured fixtures.
BENEFITS_YAML = """
cards:
  - card: amex_gold
    account: Penny's Visa
  - card: chase_sapphire_preferred
    account: No Such Card
"""

TRANSACTIONS = {
    "transactions": [
        {
            "id": 1,
            "date": "2026-11-03",
            "amount": "23.4500",
            "payee": "Uber",
            "original_name": "UBER *TRIP",
            "plaid_account_id": 119805,
        },
        {
            "id": 2,
            "date": "2026-11-05",
            "amount": "4.1000",
            "payee": "Dunkin'",
            "original_name": "DUNKIN #3321",
            "plaid_account_id": 119805,
        },
    ],
    "has_more": False,
}


@pytest.fixture
def benefits_file(hass: HomeAssistant) -> Path:
    """Write a benefits file into the test config folder."""
    path = Path(hass.config.path(BENEFITS_FILE))
    path.write_text(BENEFITS_YAML, encoding="utf-8")
    yield path
    path.unlink(missing_ok=True)


async def _setup(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    today: str = "2026-11-27 12:00:00",
) -> MockConfigEntry:
    freezer.move_to(
        datetime.fromisoformat(today).replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


def _state(hass: HomeAssistant, entry: MockConfigEntry, suffix: str):
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    assert entity_id is not None, f"no sensor ...{suffix}"
    return hass.states.get(entity_id)


async def test_no_file_means_no_benefit_entities(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    """People who only want balances must not see benefits at all."""
    registry = er.async_get(hass)
    assert not [
        entry
        for entry in registry.entities.values()
        if "benefit" in (entry.unique_id or "")
    ]


async def test_benefits_are_judged_from_transactions(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    benefits_file: Path,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Uber and Dunkin' spending show up; the dining credit is a hurry-up."""
    mock_v2.get(f"{API_BASE_V2}/transactions", json=TRANSACTIONS)
    entry = await _setup(hass, config_entry, freezer)

    uber = _state(hass, entry, "benefit_amex_gold_uber_cash")
    assert uber.state == "used"
    assert uber.attributes["last_used"] == "2026-11-03"

    dunkin = _state(hass, entry, "benefit_amex_gold_dunkin")
    assert dunkin.state == "hurry"
    assert dunkin.attributes["remaining"] == 2.9
    assert dunkin.attributes["days_left"] == 4

    dining = _state(hass, entry, "benefit_amex_gold_dining_credit")
    assert dining.state == "hurry"

    hurry = _state(hass, entry, "benefits_hurry")
    assert hurry.state == "2"
    assert {row["benefit"] for row in hurry.attributes["benefits"]} == {
        "Dining credit",
        "Dunkin' credit",
    }
    assert hurry.attributes["unmatched_cards"] == ["Chase Sapphire Preferred"]

    # Due soon is the full list, so it includes the hurry-ups and the Resy
    # credit that expires on 31 December.
    due = _state(hass, entry, "benefits_due_soon")
    assert int(due.state) >= 2

    # Only the matched card's transactions were asked for.
    urls = [
        str(call[1]) for call in mock_v2.mock_calls if "transactions" in str(call[1])
    ]
    assert len(urls) == 1
    assert "plaid_account_id=119805" in urls[0]


async def test_benefit_sits_on_the_card_device(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    benefits_file: Path,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The Amex benefits belong next to that card's balance."""
    mock_v2.get(f"{API_BASE_V2}/transactions", json=TRANSACTIONS)
    entry = await _setup(hass, config_entry, freezer)

    registry = er.async_get(hass)
    entity = registry.async_get(
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_benefit_amex_gold_uber_cash"
        )
    )
    device = dr.async_get(hass).async_get(entity.device_id)
    assert (DOMAIN, f"{entry.entry_id}_plaid_119805") in device.identifiers


async def test_a_broken_file_does_not_break_balances(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    benefits_file: Path,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A typo in the benefits file costs the benefits, never the balances."""
    benefits_file.write_text("cards:\n  - card: amex_gold\n", encoding="utf-8")
    entry = await _setup(hass, config_entry, freezer)

    assert _state(hass, entry, "plaid_119806_balance").state == "5498.2800"
    assert _state(hass, entry, "benefits_hurry").state == STATE_UNAVAILABLE


async def test_failed_transactions_fetch_does_not_break_balances(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    benefits_file: Path,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Lunch Money refusing transactions leaves balances working."""
    mock_v2.get(f"{API_BASE_V2}/transactions", status=500, json={"message": "boom"})
    entry = await _setup(hass, config_entry, freezer)

    assert _state(hass, entry, "plaid_119806_balance").state == "5498.2800"
    assert _state(hass, entry, "benefits_due_soon").state == STATE_UNAVAILABLE


async def test_transactions_are_paged(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    benefits_file: Path,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A full page with has_more set must lead to a second request."""
    with patch("custom_components.lunchmoney.api.TRANSACTION_PAGE_SIZE", 2):
        mock_v2.get(
            f"{API_BASE_V2}/transactions",
            json={**TRANSACTIONS, "has_more": True},
            params={"offset": "0"},
        )
        mock_v2.get(
            f"{API_BASE_V2}/transactions",
            json={"transactions": [], "has_more": False},
            params={"offset": "2"},
        )
        await _setup(hass, config_entry, freezer)

    urls = [
        str(call[1]) for call in mock_v2.mock_calls if "transactions" in str(call[1])
    ]
    assert len(urls) == 2
