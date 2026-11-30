"""Tests for the benefit logic itself, with no Home Assistant involved."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from custom_components.lunchmoney.benefits import (
    ANNIVERSARY_MISMATCH,
    ANNIVERSARY_NO_FEE,
    ANNIVERSARY_NOT_SET,
    ANNIVERSARY_OK,
    STATUS_DUE_SOON,
    STATUS_HURRY,
    STATUS_OPEN,
    STATUS_USED,
    BenefitsConfigError,
    Transaction,
    build_config,
    check_anniversary,
    current_period,
    earliest_period_start,
    evaluate,
    fetch_start,
    find_annual_fee,
    guess_card,
    load_catalog,
    load_definitions,
    parse_definition,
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


def _definitions(*benefits: dict, card_id: str = "gold") -> dict:
    return {
        card_id: parse_definition(
            {"id": card_id, "name": "Gold", "benefits": list(benefits)}, "test"
        )
    }


def _evaluate(
    benefits: list[dict],
    transactions: list[Transaction],
    today: str,
    anniversary: str | None = None,
    **windows: int,
):
    config, missing = build_config(
        {CARD: "gold"},
        {CARD: anniversary} if anniversary else {},
        _definitions(*benefits),
        **windows,
    )
    assert not missing
    return evaluate(config, transactions, date.fromisoformat(today))


def test_spending_at_the_merchant_uses_the_benefit() -> None:
    """A $15 Uber ride uses all of a $10 Uber credit, and no more."""
    [status] = _evaluate([UBER], [_tx("2026-11-03", "15.00", "Uber")], "2026-11-10")
    assert status.status == STATUS_USED
    assert status.used == Decimal(10)
    assert status.remaining == Decimal(0)


def test_ride_and_its_credit_are_not_counted_twice() -> None:
    """The purchase and the credit it earned are one use, not two."""
    [status] = _evaluate(
        [{**UBER, "amount": 20, "credit_names": ["uber"]}],
        [_tx("2026-11-03", "8.00", "Uber"), _tx("2026-11-04", "-8.00", "Uber")],
        "2026-11-10",
    )
    assert status.used == Decimal(8)


def test_a_statement_credit_alone_counts() -> None:
    """Resy-style benefits are only visible as the credit."""
    resy = {
        "key": "resy",
        "amount": 50,
        "resets": "semiannual",
        "credit_names": ["resy"],
    }
    [status] = _evaluate(
        [resy], [_tx("2026-08-01", "-50", "AMEX Resy Credit")], "2026-11-10"
    )
    assert status.status == STATUS_USED


def test_other_cards_and_old_periods_do_not_count() -> None:
    """Uber on a different card, or last month, leaves this month's credit open."""
    [status] = _evaluate(
        [UBER],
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
    [status] = _evaluate([UBER], [], today)
    assert status.days_left == days_left
    assert status.status == expected


def test_far_off_benefits_are_open() -> None:
    """A semiannual credit with months to go is not nagged about."""
    [status] = _evaluate([{**UBER, "resets": "semiannual"}], [], "2026-08-01")
    assert status.status == STATUS_OPEN


def test_windows_are_configurable() -> None:
    """Someone who wants a 10-day hurry-up can have one."""
    [status] = _evaluate([UBER], [], "2026-11-22", hurry_days=10)
    assert status.status == STATUS_HURRY


def test_anniversary_drives_card_year_benefits() -> None:
    """The stored "MM-DD" is what moves a card-year period."""
    hotel = {**UBER, "key": "hotel", "resets": "card_year"}
    [status] = _evaluate([hotel], [], "2026-11-29", anniversary="03-15")
    assert status.period_start == date(2026, 3, 15)


def test_earliest_start_covers_the_longest_period() -> None:
    """Transactions must be fetched back to the start of the oldest period."""
    hotel = {**UBER, "key": "hotel", "resets": "card_year"}
    config, _ = build_config({CARD: "gold"}, {CARD: "03-15"}, _definitions(UBER, hotel))
    assert earliest_period_start(config, date(2026, 11, 29)) == date(2026, 3, 15)


def test_a_card_that_no_longer_exists_is_reported() -> None:
    """A custom card deleted from the file must be named, not silently dropped."""
    config, missing = build_config({CARD: "gone"}, {}, _definitions(UBER))
    assert config.cards == ()
    assert missing == ["gone"]


# --- Card definitions --------------------------------------------------------


def test_every_catalog_card_is_valid() -> None:
    """A broken ready-made card would break everyone who uses it."""
    catalog = load_catalog()
    assert {
        "amex_gold",
        "amex_platinum",
        "chase_sapphire_preferred",
        "chase_sapphire_reserve",
    } <= catalog.keys()
    assert len(catalog) == 15
    for definition in catalog.values():
        assert definition.benefits, definition.id
        assert definition.name_words, f"{definition.id} can never be pre-selected"
        assert definition.annual_fee is not None, f"{definition.id} has no fee"
        assert (definition.benefits_url or "").startswith("https://"), definition.id


def test_southwest_priority_is_gone() -> None:
    """Its $75 travel credit ended on Dec 31, 2025; nothing else resets."""
    assert "chase_southwest_priority" not in load_catalog()


def test_annual_fee_is_read_and_inherited() -> None:
    """A correction to a shipped card keeps its fee unless it gives one."""
    base = parse_definition(
        {"id": "gold", "name": "Gold", "annual_fee": 325, "benefits": [UBER]}, "base"
    )
    assert base.annual_fee == Decimal(325)
    patched = parse_definition({"benefits": [UBER]}, "patch", base=base)
    assert patched.annual_fee == Decimal(325)
    with pytest.raises(BenefitsConfigError, match="annual_fee"):
        parse_definition({"id": "x", "annual_fee": "lots", "benefits": [UBER]}, "x")


def test_benefits_url_is_read_inherited_and_checked() -> None:
    """A correction keeps the shipped link; a link must be a web address."""
    base = parse_definition(
        {"id": "gold", "benefits_url": "https://example.com/gold", "benefits": [UBER]},
        "base",
    )
    assert base.benefits_url == "https://example.com/gold"
    patched = parse_definition({"benefits": [UBER]}, "patch", base=base)
    assert patched.benefits_url == "https://example.com/gold"
    config, _ = build_config({CARD: "gold"}, {}, {"gold": base})
    assert config.cards[0].benefits_url == "https://example.com/gold"
    with pytest.raises(BenefitsConfigError, match="benefits_url"):
        parse_definition(
            {"id": "x", "benefits_url": "example.com", "benefits": [UBER]}, "x"
        )


def test_month_amounts_change_one_month() -> None:
    """Platinum Uber Cash: $15 a month, $35 in December."""
    uber = {**UBER, "amount": 15, "month_amounts": {12: 35}}
    [november] = _evaluate([uber], [_tx("2026-11-03", "20.00", "Uber")], "2026-11-10")
    assert november.amount == Decimal(15)
    assert november.status == STATUS_USED

    [december] = _evaluate([uber], [_tx("2026-12-03", "20.00", "Uber")], "2026-12-10")
    assert december.amount == Decimal(35)
    assert december.used == Decimal(20)
    assert december.remaining == Decimal(15)
    assert december.status != STATUS_USED


@pytest.mark.parametrize(
    ("benefit", "message"),
    [
        ({**UBER, "resets": "annual", "month_amounts": {12: 35}}, "monthly"),
        ({**UBER, "month_amounts": {13: 35}}, "1 to 12"),
        ({**UBER, "month_amounts": [35]}, "month number"),
    ],
)
def test_bad_month_amounts_are_explained(benefit: dict, message: str) -> None:
    with pytest.raises(BenefitsConfigError, match=message):
        parse_definition({"id": "x", "benefits": [benefit]}, "x")


def test_platinum_uber_cash_is_bigger_in_december() -> None:
    uber = next(
        b for b in load_catalog()["amex_platinum"].benefits if b.key == "uber_cash"
    )
    assert uber.amount_for(date(2026, 11, 1)) == Decimal(15)
    assert uber.amount_for(date(2026, 12, 1)) == Decimal(35)


def test_custom_file_adds_and_corrects_cards(tmp_path: Path) -> None:
    """The file can add a new card and patch one benefit of a shipped card."""
    path = tmp_path / "benefits.yaml"
    path.write_text(
        """
cards:
  - id: my_card
    name: My Card
    benefits:
      - key: streaming
        amount: 7
        resets: monthly
        merchants: [netflix]
  - id: amex_gold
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
    cards = load_definitions(path)
    gold = {benefit.key: benefit for benefit in cards["amex_gold"].benefits}

    assert cards["my_card"].custom is True
    assert cards["amex_gold"].name == "Amex Gold"
    assert "dunkin" not in gold
    assert gold["uber_cash"].amount == Decimal(15)
    assert "resy" in gold
    # Still recognisable, because the match words came from the shipped card.
    assert cards["amex_gold"].name_words == ("gold",)


def test_no_custom_file_is_fine(tmp_path: Path) -> None:
    """Most people will never create one."""
    assert load_definitions(tmp_path / "missing.yaml") == load_catalog()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"name": "x", "benefits": [UBER]}, "needs an `id`"),
        ({"id": "x", "benefits": [{**UBER, "resets": "weekly"}]}, "resets must be"),
        (
            {"id": "x", "benefits": [{k: v for k, v in UBER.items() if k != "amount"}]},
            "missing 'amount'",
        ),
        ({"id": "x", "benefits": [{**UBER, "merchants": []}]}, "needs merchants"),
        ({"id": "x", "benefits": []}, "has no benefits"),
        ({"id": "x", "benefits": [UBER], "skip": ["nope"]}, "nope"),
    ],
)
def test_mistakes_are_explained(raw: object, message: str) -> None:
    """The error is read by whoever edited the file, so it must say what to fix."""
    with pytest.raises(BenefitsConfigError, match=message):
        parse_definition(raw, "test")


def test_a_file_without_cards_is_explained(tmp_path: Path) -> None:
    """The top-level shape is the easiest thing to get wrong."""
    path = tmp_path / "benefits.yaml"
    path.write_text("- id: x\n", encoding="utf-8")
    with pytest.raises(BenefitsConfigError, match="must start with `cards:`"):
        load_definitions(path)


# --- Guessing ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("institution", "names", "expected"),
    [
        ("American Express", ["Gold Card"], "amex_gold"),
        ("American Express", ["Delta SkyMiles Gold"], "amex_delta_gold"),
        ("American Express", ["Delta SkyMiles Gold Business"], None),
        ("American Express", ["Platinum Card"], "amex_platinum"),
        ("American Express", ["Delta SkyMiles Platinum"], "amex_delta_platinum"),
        ("American Express", ["Delta SkyMiles Reserve"], "amex_delta_reserve"),
        ("American Express", ["Hilton Honors Surpass"], "amex_hilton_surpass"),
        ("American Express", ["Hilton Honors Aspire"], "amex_hilton_aspire"),
        ("American Express", ["Marriott Bonvoy Brilliant"], "amex_marriott_brilliant"),
        ("American Express", ["Blue Cash Preferred"], "amex_blue_cash_preferred"),
        ("American Express", ["Blue Cash Everyday"], "amex_blue_cash_everyday"),
        ("Chase", ["Sapphire Preferred", None], "chase_sapphire_preferred"),
        ("Chase", ["Sapphire Reserve"], "chase_sapphire_reserve"),
        ("Chase", ["United Explorer"], "chase_united_explorer"),
        ("Chase", ["Southwest Rapid Rewards Priority"], None),
        ("Capital One", ["Venture X Rewards"], "capital_one_venture_x"),
        ("Capital One", ["Venture Rewards"], None),
        ("Citi", ["Strata Premier"], "citi_strata_premier"),
        ("Chase", ["Freedom", "Penny's Visa"], None),
        (None, ["Amex Gold"], "amex_gold"),
    ],
)
def test_guessing_errs_towards_no_answer(
    institution: str | None, names: list[str | None], expected: str | None
) -> None:
    """A pre-selected wrong card is worse than none."""
    assert guess_card(load_catalog(), institution, names) == expected


# --- Accounts and transactions -----------------------------------------------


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


# --- Validation fixes: duplicates, truncation, visibility, anniversaries ------


def test_a_purchase_imported_twice_counts_once() -> None:
    """Two identical $4 Dunkin' rows on one day are one $4 purchase."""
    dunkin = {**UBER, "key": "dunkin", "amount": 7, "merchants": ["dunkin"]}
    [status] = _evaluate(
        [dunkin],
        [_tx("2026-11-04", "4.00", "Dunkin'"), _tx("2026-11-04", "4.00", "Dunkin'")],
        "2026-11-10",
    )
    assert status.used == Decimal(4)
    assert len(status.counted) == 1
    assert [t.date for t in status.duplicates] == [date(2026, 11, 4)]


def test_same_amount_on_different_days_is_not_a_duplicate() -> None:
    """Two coffees on two days are two purchases."""
    dunkin = {**UBER, "key": "dunkin", "amount": 7, "merchants": ["dunkin"]}
    [status] = _evaluate(
        [dunkin],
        [_tx("2026-11-04", "3.00", "Dunkin'"), _tx("2026-11-05", "3.00", "Dunkin'")],
        "2026-11-10",
    )
    assert status.used == Decimal(6)
    assert status.duplicates == ()


def test_truncated_airline_descriptors_count() -> None:
    """Southwest fares post as "SOUTHWES 5262…" and must count."""
    aspire = load_catalog()["amex_hilton_aspire"]
    config, _ = build_config(
        {CARD: "amex_hilton_aspire"}, {}, {"amex_hilton_aspire": aspire}
    )
    statuses = evaluate(
        config,
        [
            _tx("2026-10-08", "20.80", "SOUTHWES 5262183"),
            _tx("2026-11-16", "20.40", "SOUTHWES 5262194"),
            # Last quarter, so not counted.
            _tx("2026-09-20", "50.40", "Southwest Airlines"),
        ],
        date(2026, 11, 29),
    )
    flight = next(s for s in statuses if s.benefit.key == "flight_credit")
    assert flight.used == Decimal("41.20")
    assert len(flight.counted) == 2


def test_punctuation_and_spacing_do_not_matter() -> None:
    """ "FIVEGUYS" and "Five Guys" are the same merchant."""
    guys = {**UBER, "key": "guys", "amount": 10, "merchants": ["five guys"]}
    [status] = _evaluate(
        [guys], [_tx("2026-11-03", "9.00", "FIVEGUYS #12")], "2026-11-10"
    )
    assert status.used == Decimal(9)


def test_counted_transactions_are_labelled() -> None:
    """Each counted row says whether it was a purchase or a credit."""
    [status] = _evaluate(
        [{**UBER, "credit_names": ["uber"]}],
        [_tx("2026-11-03", "6.00", "Uber"), _tx("2026-11-04", "-10.00", "Uber Credit")],
        "2026-11-10",
    )
    assert [item.kind for item in status.counted] == ["purchase", "credit"]
    assert status.counted_by == "credit"
    assert status.used == Decimal(10)


def test_card_year_cards_fetch_far_enough_to_find_the_fee() -> None:
    """A wrong anniversary can only be spotted if last year's fee is fetched."""
    hotel = {**UBER, "key": "hotel", "resets": "card_year"}
    config, _ = build_config({CARD: "gold"}, {CARD: "11-20"}, _definitions(hotel))
    assert fetch_start(config, CARD, date(2026, 11, 29)) == date(2025, 10, 25)


@pytest.mark.parametrize(
    ("anniversary", "fee_day", "expected"),
    [
        ((10, 1), "2026-10-01", ANNIVERSARY_OK),
        ((10, 20), "2026-10-01", ANNIVERSARY_MISMATCH),
        ((1, 1), "2026-06-01", ANNIVERSARY_MISMATCH),
        ((12, 30), "2026-01-03", ANNIVERSARY_OK),  # across New Year
        (None, "2026-06-01", ANNIVERSARY_NOT_SET),
        ((6, 1), None, ANNIVERSARY_NO_FEE),
    ],
)
def test_anniversary_is_checked_against_the_annual_fee(
    anniversary: tuple[int, int] | None, fee_day: str | None, expected: str
) -> None:
    """The fee's posting date is the evidence for when the card year starts."""
    transactions = [_tx("2026-11-03", "15.00", "Uber")]
    if fee_day:
        transactions.append(_tx(fee_day, "229.00", "ANNUAL MEMBERSHIP FEE"))
    check = check_anniversary(anniversary, find_annual_fee(transactions, CARD))
    assert check.status == expected
    if fee_day:
        assert check.suggested == fee_day[5:]
