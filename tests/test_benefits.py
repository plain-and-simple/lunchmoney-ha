"""Tests for the benefit logic itself, with no Home Assistant involved."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from custom_components.lunchmoney.benefits import (
    CATALOG_DIR,
    STATUS_DUE_SOON,
    STATUS_HURRY,
    STATUS_OPEN,
    STATUS_USED,
    BenefitsConfigError,
    Transaction,
    current_period,
    earliest_period_start,
    evaluate,
    load_config,
    match_account,
    parse_config,
    transaction_from_api,
)

CARD = "plaid_1"


def _tx(day: str, amount: str, payee: str, account: str | None = CARD) -> Transaction:
    return Transaction(
        date=date.fromisoformat(day),
        amount=Decimal(amount),
        payee=payee,
        original_name="",
        account_key=account,
    )


def _one(raw_benefit: dict, **card) -> dict:
    return {"cards": [{"account": "Gold", "benefits": [raw_benefit], **card}]}


UBER = {
    "key": "uber",
    "name": "Uber Cash",
    "amount": 10,
    "resets": "monthly",
    "merchants": ["uber"],
}


# --- Periods -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("resets", "today", "expected"),
    [
        ("monthly", "2026-02-10", ("2026-02-01", "2026-02-28")),
        ("monthly", "2026-12-31", ("2026-12-01", "2026-12-31")),
        ("quarterly", "2026-05-15", ("2026-04-01", "2026-06-30")),
        ("semiannual", "2026-06-30", ("2026-01-01", "2026-06-30")),
        ("semiannual", "2026-07-01", ("2026-07-01", "2026-12-31")),
        ("annual", "2026-11-29", ("2026-01-01", "2026-12-31")),
    ],
)
def test_calendar_periods(resets: str, today: str, expected: tuple[str, str]) -> None:
    """Calendar periods must line up with what the issuer resets on."""
    start, end = current_period(resets, date.fromisoformat(today))
    assert (start.isoformat(), end.isoformat()) == expected


def test_card_year_runs_from_the_anniversary() -> None:
    """A March anniversary means November sits in the year that began in March."""
    start, end = current_period("card_year", date(2026, 11, 29), (3, 15))
    assert (start, end) == (date(2026, 3, 15), date(2027, 3, 14))

    start, end = current_period("card_year", date(2026, 2, 1), (3, 15))
    assert (start, end) == (date(2025, 3, 15), date(2026, 3, 14))


def test_card_year_survives_a_leap_day_anniversary() -> None:
    """29 February must not crash in a year that does not have one."""
    start, end = current_period("card_year", date(2027, 6, 1), (2, 29))
    assert start == date(2027, 2, 28)
    assert end == date(2028, 2, 28)


# --- Evaluation --------------------------------------------------------------


def _evaluate(raw: dict, transactions: list[Transaction], today: str):
    config = parse_config(raw)
    keys = {card.key: CARD for card in config.cards}
    return evaluate(config, keys, transactions, date.fromisoformat(today))


def test_spending_at_the_merchant_uses_the_benefit() -> None:
    """A $15 Uber ride uses all of a $10 Uber credit, and no more."""
    [status] = _evaluate(_one(UBER), [_tx("2026-11-03", "15.00", "Uber")], "2026-11-10")
    assert status.status == STATUS_USED
    assert status.used == Decimal(10)
    assert status.remaining == Decimal(0)


def test_ride_and_its_credit_are_not_counted_twice() -> None:
    """The purchase and the credit it earned are one use, not two."""
    raw = _one({**UBER, "amount": 20, "credit_names": ["uber"]})
    [status] = _evaluate(
        raw,
        [_tx("2026-11-03", "8.00", "Uber"), _tx("2026-11-04", "-8.00", "Uber")],
        "2026-11-10",
    )
    assert status.used == Decimal(8)


def test_a_statement_credit_alone_counts() -> None:
    """Resy-style benefits are only visible as the credit."""
    raw = _one(
        {
            "key": "resy",
            "amount": 50,
            "resets": "semiannual",
            "credit_names": ["resy"],
        }
    )
    [status] = _evaluate(
        raw, [_tx("2026-08-01", "-50", "AMEX Resy Credit")], "2026-11-10"
    )
    assert status.status == STATUS_USED


def test_other_cards_and_old_periods_do_not_count() -> None:
    """Uber on a different card, or last month, leaves this month's credit open."""
    [status] = _evaluate(
        _one(UBER),
        [
            _tx("2026-11-03", "15.00", "Uber", account="plaid_2"),
            _tx("2026-10-30", "15.00", "Uber"),
        ],
        "2026-11-10",
    )
    assert status.used == Decimal(0)
    assert status.status == STATUS_DUE_SOON


@pytest.mark.parametrize(
    ("today", "days_left", "expected"),
    [
        ("2026-11-30", 1, STATUS_HURRY),
        ("2026-11-26", 5, STATUS_HURRY),
        ("2026-11-25", 6, STATUS_DUE_SOON),
    ],
)
def test_urgency_counts_today(today: str, days_left: int, expected: str) -> None:
    """The last day of the month is "1 day left" and is a hurry-up."""
    [status] = _evaluate(_one(UBER), [], today)
    assert status.days_left == days_left
    assert status.status == expected


def test_far_off_benefits_are_open() -> None:
    """A semiannual credit with months to go is not nagged about."""
    raw = _one({**UBER, "resets": "semiannual"})
    [status] = _evaluate(raw, [], "2026-08-01")
    assert status.status == STATUS_OPEN


def test_windows_come_from_the_file() -> None:
    """Someone who wants a 10-day hurry-up can have one."""
    raw = {**_one(UBER), "hurry_days": 10}
    [status] = _evaluate(raw, [], "2026-11-22")
    assert status.status == STATUS_HURRY


def test_unmatched_card_reports_benefits_unused() -> None:
    """A typo in `account:` must still show the benefits, not hide them."""
    config = parse_config(_one(UBER))
    [status] = evaluate(
        config, {}, [_tx("2026-11-03", "15", "Uber")], date(2026, 11, 10)
    )
    assert status.account_key is None
    assert status.used == Decimal(0)


def test_earliest_start_covers_the_longest_period() -> None:
    """Transactions must be fetched back to the start of the oldest period."""
    raw = {
        "cards": [
            {"account": "A", "benefits": [UBER]},
            {
                "account": "B",
                "anniversary": "03-15",
                "benefits": [{**UBER, "key": "hotel", "resets": "card_year"}],
            },
        ]
    }
    assert earliest_period_start(parse_config(raw), date(2026, 11, 29)) == date(
        2026, 3, 15
    )


# --- Configuration -----------------------------------------------------------


def test_catalog_cards_load_and_can_be_corrected(tmp_path: Path) -> None:
    """A ready-made card loads, and the user's own entry replaces one benefit."""
    path = tmp_path / "benefits.yaml"
    path.write_text(
        """
cards:
  - card: amex_gold
    account: Gold Card
    skip: [dunkin]
    benefits:
      - key: uber_cash
        name: Uber Cash
        amount: 15
        resets: monthly
        merchants: [uber]
""",
        encoding="utf-8",
    )
    config = load_config(path)
    [card] = config.cards
    benefits = {benefit.key: benefit for benefit in card.benefits}

    assert card.name == "Amex Gold"
    assert "dunkin" not in benefits
    assert benefits["uber_cash"].amount == Decimal(15)
    assert "resy" in benefits


def test_every_catalog_card_is_valid() -> None:
    """A broken ready-made card would break everyone who uses it."""
    for path in CATALOG_DIR.glob("*.yaml"):
        config = parse_config({"cards": [{"card": path.stem, "account": "x"}]})
        assert config.cards[0].benefits, path.name


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"cards": [{"benefits": [UBER]}]}, "needs `account`"),
        (_one({**UBER, "resets": "weekly"}), "resets must be one of"),
        (_one({k: v for k, v in UBER.items() if k != "amount"}), "missing 'amount'"),
        (_one({**UBER, "merchants": []}), "needs merchants or credit_names"),
        (_one(UBER, anniversary="March"), "anniversary"),
        ({"cards": [{"card": "unobtainium", "account": "x"}]}, "no ready-made card"),
        ({"cards": [{"card": "amex_gold", "account": "x", "skip": ["nope"]}]}, "nope"),
        ("just text", "must start with `cards:`"),
    ],
)
def test_mistakes_are_explained(raw: object, message: str) -> None:
    """The error is read by whoever edited the file, so it must say what to fix."""
    with pytest.raises(BenefitsConfigError, match=message):
        parse_config(raw)


def test_duplicate_cards_need_their_own_keys() -> None:
    """Two of the same card would otherwise collide on entity ids."""
    raw = {
        "cards": [
            {"card": "amex_gold", "account": "Mine"},
            {"card": "amex_gold", "account": "Partner's"},
        ]
    }
    with pytest.raises(BenefitsConfigError, match="share the key"):
        parse_config(raw)


# --- Accounts and transactions -----------------------------------------------


def test_account_matching_is_exact() -> None:
    """ "Gold" must not grab a card that merely contains the word."""
    [card] = parse_config(_one(UBER)).cards
    accounts = [
        ("plaid_1", ["Gold Delta SkyMiles", None]),
        ("plaid_2", ["gold", "Amex Gold"]),
    ]
    assert match_account(card, accounts) == "plaid_2"


def test_transactions_from_either_api_version() -> None:
    """v1 says asset_id, v2 says manual_account_id; both are the same thing."""
    v2 = transaction_from_api(
        {
            "date": "2026-11-03",
            "amount": "12.5000",
            "payee": "Uber",
            "plaid_account_id": 7,
        }
    )
    v1 = transaction_from_api({"date": "2026-11-03", "amount": "-4", "asset_id": 9})

    assert v2.account_key == "plaid_7"
    assert v2.amount == Decimal("12.5")
    assert v1.account_key == "manual_9"
    assert transaction_from_api({"payee": "no date"}) is None
