"""Tests for the benefit sensors and screens, end to end through Home Assistant."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.lunchmoney.const import (
    API_BASE_V2,
    BENEFITS_FILE,
    CONF_API_KEY,
    CONF_BENEFIT_ANNIVERSARIES,
    CONF_BENEFIT_CARDS,
    CONF_DUE_SOON_DAYS,
    CONF_HURRY_DAYS,
    CONF_SCAN_INTERVAL,
    DOMAIN,
)
from homeassistant import config_entries
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util import dt as dt_util

from .conftest import TEST_TOKEN

# Plaid 119805 ("Penny's Visa") is set up as an Amex Gold, and manual 219909
# (a WeBank card) as a Sapphire Preferred.
GOLD = "plaid_119805"
SAPPHIRE = "manual_219909"
BENEFIT_OPTIONS = {
    CONF_BENEFIT_CARDS: {GOLD: "amex_gold", SAPPHIRE: "chase_sapphire_preferred"},
    CONF_BENEFIT_ANNIVERSARIES: {SAPPHIRE: "03-15"},
}

# Field labels in the screens are the accounts' own names.
GOLD_LABEL = "Penny's Visa ••1973"
SAPPHIRE_LABEL = "WeBank Travel Card"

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
def benefits_entry(config_entry: MockConfigEntry) -> MockConfigEntry:
    """Return the standard entry with two cards chosen in the setup screen."""
    return MockConfigEntry(
        domain=config_entry.domain,
        title=config_entry.title,
        unique_id=config_entry.unique_id,
        data=dict(config_entry.data),
        options=BENEFIT_OPTIONS,
    )


@pytest.fixture
def custom_file(hass: HomeAssistant) -> Path:
    """Return the custom cards file path, removed again afterwards."""
    path = Path(hass.config.path(BENEFITS_FILE))
    yield path
    path.unlink(missing_ok=True)


@pytest.fixture
def frozen_today(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    """Pin "today" to 27 November 2026, four days before the month ends."""
    freezer.move_to(datetime(2026, 11, 27, 12, tzinfo=dt_util.get_default_time_zone()))
    return freezer


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _state(hass: HomeAssistant, entry: MockConfigEntry, suffix: str):
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    assert entity_id is not None, f"no sensor ...{suffix}"
    return hass.states.get(entity_id)


def _transaction_urls(mock: AiohttpClientMocker) -> list[str]:
    return [str(call[1]) for call in mock.mock_calls if "transactions" in str(call[1])]


# --- Sensors -----------------------------------------------------------------


async def test_nothing_chosen_means_no_benefit_entities(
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
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """Uber and Dunkin' spending show up; the dining credit is a hurry-up."""
    mock_v2.get(f"{API_BASE_V2}/transactions", json=TRANSACTIONS)
    entry = await _setup(hass, benefits_entry)

    uber = _state(hass, entry, f"benefit_{GOLD}_amex_gold_uber_cash")
    assert uber.state == "used"
    assert uber.attributes["last_used"] == "2026-11-03"

    dunkin = _state(hass, entry, f"benefit_{GOLD}_amex_gold_dunkin")
    assert dunkin.state == "hurry"
    assert dunkin.attributes["remaining"] == 2.9
    assert dunkin.attributes["days_left"] == 4

    assert _state(hass, entry, f"benefit_{GOLD}_amex_gold_dining_credit").state == (
        "hurry"
    )

    hotel = _state(
        hass, entry, f"benefit_{SAPPHIRE}_chase_sapphire_preferred_hotel_credit"
    )
    assert hotel.state == "open"
    assert hotel.attributes["period_start"] == "2026-03-15"
    assert hotel.attributes["anniversary_set"] is True

    hurry = _state(hass, entry, "benefits_hurry")
    assert hurry.state == "2"
    assert {row["benefit"] for row in hurry.attributes["benefits"]} == {
        "Dining credit",
        "Dunkin' credit",
    }

    # Due soon is the full list, hurry-ups included. The Resy credit runs to
    # 31 December, 35 days away, so it is not on it yet.
    due = _state(hass, entry, "benefits_due_soon")
    assert due.state == "2"
    assert _state(hass, entry, f"benefit_{GOLD}_amex_gold_resy").state == "open"

    # Only the chosen cards' transactions were asked for, each by its own id.
    urls = _transaction_urls(mock_v2)
    assert len(urls) == 2
    assert any("plaid_account_id=119805" in url for url in urls)
    assert any("manual_account_id=219909" in url for url in urls)


async def test_benefit_sits_on_the_card_device(
    hass: HomeAssistant,
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """The Amex benefits belong next to that card's balance."""
    mock_v2.get(f"{API_BASE_V2}/transactions", json=TRANSACTIONS)
    entry = await _setup(hass, benefits_entry)

    registry = er.async_get(hass)
    entity = registry.async_get(
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_benefit_{GOLD}_amex_gold_uber_cash"
        )
    )
    device = dr.async_get(hass).async_get(entity.device_id)
    assert (DOMAIN, f"{entry.entry_id}_{GOLD}") in device.identifiers


GOLD_URL = "https://www.americanexpress.com/us/credit-cards/card/gold-card/"


async def test_card_device_links_to_its_benefits_page(
    hass: HomeAssistant,
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """The card's device has a Visit link, and every sensor carries it too."""
    mock_v2.get(f"{API_BASE_V2}/transactions", json=TRANSACTIONS)
    entry = await _setup(hass, benefits_entry)
    devices = dr.async_get(hass)

    def link(account: str) -> str | None:
        device = devices.async_get_device(
            identifiers={(DOMAIN, f"{entry.entry_id}_{account}")}
        )
        return device.configuration_url

    assert link(GOLD) == GOLD_URL
    assert link(SAPPHIRE) == (
        "https://creditcards.chase.com/rewards-credit-cards/sapphire/preferred"
    )
    uber = _state(hass, entry, f"benefit_{GOLD}_amex_gold_uber_cash")
    assert uber.attributes["benefits_url"] == GOLD_URL

    # Untracking a card takes its link away too.
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_BENEFIT_CARDS: {GOLD: "amex_gold"},
            CONF_BENEFIT_ANNIVERSARIES: {},
        },
    )
    await hass.async_block_till_done()
    assert link(SAPPHIRE) is None
    assert link(GOLD) == GOLD_URL


async def test_custom_cards_from_the_file_are_tracked(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    custom_file: Path,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """A card described in the file works exactly like a ready-made one."""
    custom_file.write_text(
        """
cards:
  - id: my_card
    name: My Card
    benefits:
      - key: rides
        name: Ride credit
        amount: 5
        resets: monthly
        merchants: [uber]
""",
        encoding="utf-8",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=config_entry.unique_id,
        data=dict(config_entry.data),
        options={CONF_BENEFIT_CARDS: {GOLD: "my_card"}},
    )
    mock_v2.get(f"{API_BASE_V2}/transactions", json=TRANSACTIONS)
    await _setup(hass, entry)

    assert _state(hass, entry, f"benefit_{GOLD}_my_card_rides").state == "used"


async def test_a_broken_file_does_not_break_balances(
    hass: HomeAssistant,
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    custom_file: Path,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """A typo in the custom cards file costs the benefits, never the balances."""
    custom_file.write_text("cards:\n  - name: no id\n", encoding="utf-8")
    entry = await _setup(hass, benefits_entry)

    assert _state(hass, entry, "plaid_119806_balance").state == "5498.2800"
    assert _state(hass, entry, "benefits_hurry").state == STATE_UNAVAILABLE


async def test_failed_transactions_fetch_does_not_break_balances(
    hass: HomeAssistant,
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """Lunch Money refusing transactions leaves balances working."""
    mock_v2.get(f"{API_BASE_V2}/transactions", status=500, json={"message": "boom"})
    entry = await _setup(hass, benefits_entry)

    assert _state(hass, entry, "plaid_119806_balance").state == "5498.2800"
    assert _state(hass, entry, "benefits_due_soon").state == STATE_UNAVAILABLE


async def test_transactions_are_paged(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """A full page with has_more set must lead to a second request."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=config_entry.unique_id,
        data=dict(config_entry.data),
        options={CONF_BENEFIT_CARDS: {GOLD: "amex_gold"}},
    )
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
        await _setup(hass, entry)

    assert len(_transaction_urls(mock_v2)) == 2


# --- Screens -----------------------------------------------------------------


async def test_first_setup_offers_benefits_and_guesses(
    hass: HomeAssistant, mock_v2: AiohttpClientMocker
) -> None:
    """After the token, the user picks cards; recognised ones are pre-selected."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: TEST_TOKEN}
    )
    assert result["step_id"] == "benefits"

    # Every credit card is offered, and nothing in the fixtures is recognisable.
    schema = {str(key): key for key in result["data_schema"].schema}
    assert GOLD_LABEL in schema
    assert SAPPHIRE_LABEL in schema
    assert schema[GOLD_LABEL].default() == "none"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {GOLD_LABEL: "amex_gold", SAPPHIRE_LABEL: "chase_sapphire_preferred"},
    )
    # Sapphire has a card-year credit, so its anniversary is asked for.
    assert result["step_id"] == "anniversaries"
    assert [str(key) for key in result["data_schema"].schema] == [SAPPHIRE_LABEL]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {SAPPHIRE_LABEL: "2019-03-15"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_BENEFIT_CARDS] == {
        GOLD: "amex_gold",
        SAPPHIRE: "chase_sapphire_preferred",
    }
    assert result["options"][CONF_BENEFIT_ANNIVERSARIES] == {SAPPHIRE: "03-15"}


async def test_skipping_benefits_at_setup(
    hass: HomeAssistant, mock_v2: AiohttpClientMocker
) -> None:
    """Leaving every card on Not tracked finishes setup with nothing tracked."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: TEST_TOKEN}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_BENEFIT_CARDS] == {}


async def test_configure_changes_cards_and_keeps_other_options(
    hass: HomeAssistant,
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """Existing users get the same screen under Configure, with saved choices."""
    mock_v2.get(f"{API_BASE_V2}/transactions", json=TRANSACTIONS)
    entry = await _setup(
        hass,
        MockConfigEntry(
            domain=DOMAIN,
            unique_id=benefits_entry.unique_id,
            data=dict(benefits_entry.data),
            options={**BENEFIT_OPTIONS, CONF_SCAN_INTERVAL: 30},
        ),
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "benefits"}
    )
    assert result["step_id"] == "benefits"
    schema = {str(key): key for key in result["data_schema"].schema}
    assert schema[GOLD_LABEL].default() == "amex_gold"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            GOLD_LABEL: "amex_gold",
            SAPPHIRE_LABEL: "none",
            CONF_DUE_SOON_DAYS: 14,
            CONF_HURRY_DAYS: 3,
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_BENEFIT_CARDS] == {GOLD: "amex_gold"}
    assert entry.options[CONF_HURRY_DAYS] == 3
    assert entry.options[CONF_SCAN_INTERVAL] == 30


async def test_configure_explains_a_broken_custom_file(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    custom_file: Path,
) -> None:
    """The error in the file is shown on screen, not only in the log."""
    custom_file.write_text("cards: [{name: no id}]\n", encoding="utf-8")

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "benefits"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "custom_cards_invalid"
    assert "needs an `id`" in result["description_placeholders"]["error"]


# --- Validation fixes --------------------------------------------------------

FEE_ROW = {
    "id": 9,
    "date": "2026-06-01",
    "amount": "95.0000",
    "payee": "Annual Membership Fee",
    "original_name": "ANNUAL MEMBERSHIP FEE",
    "manual_account_id": 219909,
}


async def test_sensor_lists_what_counted(
    hass: HomeAssistant,
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """The transactions behind a benefit are on the sensor, labelled."""
    duplicate = {**TRANSACTIONS["transactions"][1], "id": 3}
    mock_v2.get(
        f"{API_BASE_V2}/transactions",
        json={"transactions": [*TRANSACTIONS["transactions"], duplicate]},
    )
    entry = await _setup(hass, benefits_entry)

    uber = _state(hass, entry, f"benefit_{GOLD}_amex_gold_uber_cash")
    assert uber.attributes["counted_by"] == "purchase"
    assert uber.attributes["transactions"] == [
        {"date": "2026-11-03", "payee": "Uber", "amount": 23.45, "kind": "purchase"}
    ]

    # The same Dunkin' purchase imported twice counts once, and is shown.
    dunkin = _state(hass, entry, f"benefit_{GOLD}_amex_gold_dunkin")
    assert dunkin.attributes["used"] == 4.1
    assert dunkin.attributes["duplicates_ignored"] == [
        {"date": "2026-11-05", "payee": "Dunkin'", "amount": 4.1}
    ]


async def test_wrong_anniversary_raises_a_repair_and_clears_when_fixed(
    hass: HomeAssistant,
    benefits_entry: MockConfigEntry,
    mock_v2: AiohttpClientMocker,
    frozen_today: FrozenDateTimeFactory,
) -> None:
    """A March anniversary against a June fee is flagged until corrected."""
    mock_v2.get(
        f"{API_BASE_V2}/transactions",
        json={"transactions": [*TRANSACTIONS["transactions"], FEE_ROW]},
    )
    entry = await _setup(hass, benefits_entry)
    issues = ir.async_get(hass)
    issue_id = f"anniversary_{entry.entry_id}_{SAPPHIRE}_chase_sapphire_preferred"

    hotel = _state(
        hass, entry, f"benefit_{SAPPHIRE}_chase_sapphire_preferred_hotel_credit"
    )
    assert hotel.attributes["anniversary_check"] == "mismatch"
    assert hotel.attributes["suggested_anniversary"] == "06-01"
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    # The Configure screen offers the fee date and says why.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "benefits"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            GOLD_LABEL: "amex_gold",
            SAPPHIRE_LABEL: "chase_sapphire_preferred",
            CONF_DUE_SOON_DAYS: 30,
            CONF_HURRY_DAYS: 5,
        },
    )
    assert result["step_id"] == "anniversaries"
    assert "2026-06-01" in result["description_placeholders"]["fee_hints"]
    assert "doesn't match" in result["description_placeholders"]["fee_hints"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {SAPPHIRE_LABEL: "2024-06-01"}
    )
    await hass.async_block_till_done()

    assert entry.options[CONF_BENEFIT_ANNIVERSARIES] == {SAPPHIRE: "06-01"}
    hotel = _state(
        hass, entry, f"benefit_{SAPPHIRE}_chase_sapphire_preferred_hotel_credit"
    )
    # Recomputed straight after saving: the card year now starts on 1 June.
    assert hotel.attributes["period_start"] == "2026-06-01"
    assert hotel.attributes["anniversary_check"] == "ok"
    assert issues.async_get_issue(DOMAIN, issue_id) is None


def test_dropdown_names_show_the_annual_fee() -> None:
    """People often know a card by its fee, so it is in the dropdown name."""
    from custom_components.lunchmoney.benefits import load_catalog
    from custom_components.lunchmoney.benefits_flow import card_options

    labels = {
        option["value"]: option["label"] for option in card_options(load_catalog())
    }
    assert labels["none"] == "Not tracked"
    assert labels["amex_gold"] == "Amex Gold ($325/yr)"
    assert labels["amex_platinum"] == "Amex Platinum ($895/yr)"
    assert labels["amex_blue_cash_everyday"] == (
        "Amex Blue Cash Everyday (no annual fee)"
    )
