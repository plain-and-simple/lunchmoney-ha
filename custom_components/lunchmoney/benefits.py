"""Card benefit tracking: which credits are still unused, and how long is left.

This module deliberately imports nothing from Home Assistant. It is plain logic
over plain data — a benefits file and a list of transactions in, a list of
benefit statuses out — so it can be tested on its own and reused outside Home
Assistant (a script, a GitHub Action, a web demo) without dragging the
integration along.

The model is small on purpose:

- A *benefit* is a fixed amount of value that resets on a schedule: $10 of Uber
  every month, $50 at Resy every half year, $50 of hotels every card year.
- A benefit is *used* by spending at a matching merchant on the right card, or
  by a statement credit with a matching name landing on that card.
- Whatever is left when the period ends is lost. The point of all this is to
  say so while there is still time to do something about it.

Nothing here tries to know every credit card. The integration ships a handful
of ready-made card definitions (see `catalog/`), and anyone can describe their
own cards in their benefits file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

CATALOG_DIR = Path(__file__).parent / "catalog"

# How a benefit's period is laid out. Calendar periods are the same for every
# card; `card_year` runs from the user's card anniversary instead, which is how
# most annual credits (hotel, travel) actually reset.
RESETS_MONTHLY = "monthly"
RESETS_QUARTERLY = "quarterly"
RESETS_SEMIANNUAL = "semiannual"
RESETS_ANNUAL = "annual"
RESETS_CARD_YEAR = "card_year"
RESETS = (
    RESETS_MONTHLY,
    RESETS_QUARTERLY,
    RESETS_SEMIANNUAL,
    RESETS_ANNUAL,
    RESETS_CARD_YEAR,
)

# Benefit states, most urgent first. These double as sensor states, so they
# must stay slugs.
STATUS_HURRY = "hurry"
STATUS_DUE_SOON = "due_soon"
STATUS_OPEN = "open"
STATUS_USED = "used"
STATUSES = [STATUS_HURRY, STATUS_DUE_SOON, STATUS_OPEN, STATUS_USED]

DEFAULT_DUE_SOON_DAYS = 30
DEFAULT_HURRY_DAYS = 5


class BenefitsConfigError(ValueError):
    """The benefits file could not be understood.

    The message is written for the person who edits the file, because they are
    the one who will read it in the Home Assistant log.
    """


@dataclass(frozen=True, slots=True)
class Benefit:
    """One resetting credit on one card."""

    key: str
    name: str
    amount: Decimal
    resets: str
    # Lower-case substrings matched against a transaction's payee and original
    # bank description. Spending that matches counts towards the benefit.
    merchants: tuple[str, ...] = ()
    # Lower-case substrings matched against *credits* (negative amounts). Some
    # benefits are only visible as the statement credit, not the purchase.
    credit_names: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True, slots=True)
class Card:
    """A card the user holds, tied to one Lunch Money account."""

    key: str
    name: str
    # Matched against the Lunch Money account's name, display name, combined
    # "Institution Name" label, or last four digits.
    account: str
    anniversary: tuple[int, int] | None
    benefits: tuple[Benefit, ...]


@dataclass(frozen=True, slots=True)
class BenefitsConfig:
    """Everything read from the user's benefits file."""

    cards: tuple[Card, ...]
    due_soon_days: int = DEFAULT_DUE_SOON_DAYS
    hurry_days: int = DEFAULT_HURRY_DAYS


@dataclass(frozen=True, slots=True)
class Transaction:
    """The few transaction fields benefit matching needs.

    `amount` follows Lunch Money's convention: positive is money spent, negative
    is money coming back (refunds and statement credits).
    """

    date: date
    amount: Decimal
    payee: str
    original_name: str
    account_key: str | None

    @property
    def search_text(self) -> str:
        """Return everything a merchant pattern is allowed to match, lowered."""
        return f"{self.payee} {self.original_name}".lower()


@dataclass(frozen=True, slots=True)
class BenefitStatus:
    """Where one benefit stands today."""

    card: Card
    benefit: Benefit
    account_key: str | None
    period_start: date
    period_end: date
    days_left: int
    used: Decimal
    status: str
    matches: tuple[Transaction, ...] = field(default=())

    @property
    def key(self) -> str:
        """Return an id unique across the whole benefits file."""
        return f"{self.card.key}_{self.benefit.key}"

    @property
    def remaining(self) -> Decimal:
        """Return how much of the benefit is still on the table."""
        return max(self.benefit.amount - self.used, Decimal(0))


# --- Periods -----------------------------------------------------------------


def _add_months(day: date, months: int) -> date:
    """Return the first of the month `months` after `day`'s month."""
    index = day.year * 12 + (day.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def _safe_date(year: int, month: int, day: int) -> date:
    """Build a date, pulling 29 February back to the 28th in short years."""
    try:
        return date(year, month, day)
    except ValueError:
        return date(year, month, 28)


def current_period(
    resets: str, today: date, anniversary: tuple[int, int] | None = None
) -> tuple[date, date]:
    """Return the first and last day (inclusive) of the period containing today."""
    if resets == RESETS_MONTHLY:
        start = today.replace(day=1)
        return start, _add_months(start, 1) - timedelta(days=1)

    if resets == RESETS_QUARTERLY:
        start = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
        return start, _add_months(start, 3) - timedelta(days=1)

    if resets == RESETS_SEMIANNUAL:
        start = date(today.year, 1 if today.month <= 6 else 7, 1)
        return start, _add_months(start, 6) - timedelta(days=1)

    if resets == RESETS_ANNUAL:
        return date(today.year, 1, 1), date(today.year, 12, 31)

    if resets == RESETS_CARD_YEAR:
        if anniversary is None:
            # Without an anniversary the calendar year is the least-wrong
            # guess. The sensor reports `anniversary_set: false` so the guess
            # is visible rather than silent.
            return date(today.year, 1, 1), date(today.year, 12, 31)
        month, day = anniversary
        start = _safe_date(today.year, month, day)
        if start > today:
            start = _safe_date(today.year - 1, month, day)
        end = _safe_date(start.year + 1, month, day) - timedelta(days=1)
        return start, end

    raise BenefitsConfigError(f"unknown reset schedule {resets!r}")


def earliest_period_start(config: BenefitsConfig, today: date) -> date:
    """Return how far back transactions are needed to judge every benefit."""
    starts = [
        current_period(benefit.resets, today, card.anniversary)[0]
        for card in config.cards
        for benefit in card.benefits
    ]
    return min(starts, default=today)


# --- Evaluation --------------------------------------------------------------


def _matches(patterns: tuple[str, ...], transaction: Transaction) -> bool:
    text = transaction.search_text
    return any(pattern in text for pattern in patterns)


def evaluate_benefit(
    card: Card,
    benefit: Benefit,
    account_key: str | None,
    transactions: list[Transaction],
    today: date,
    *,
    due_soon_days: int = DEFAULT_DUE_SOON_DAYS,
    hurry_days: int = DEFAULT_HURRY_DAYS,
) -> BenefitStatus:
    """Work out how much of one benefit is used and how urgent the rest is.

    Spending and credits are totalled separately and the larger one wins, rather
    than being added. A $15 Uber ride and the $10 Uber credit it earned are the
    same use of the benefit seen from two sides; adding them would mark a $10
    benefit as used twice over.
    """
    start, end = current_period(benefit.resets, today, card.anniversary)

    spent = Decimal(0)
    credited = Decimal(0)
    matches: list[Transaction] = []

    for transaction in transactions:
        if account_key is None or transaction.account_key != account_key:
            continue
        if not start <= transaction.date <= end:
            continue
        if transaction.amount > 0 and _matches(benefit.merchants, transaction):
            spent += transaction.amount
            matches.append(transaction)
        elif transaction.amount < 0 and _matches(benefit.credit_names, transaction):
            credited += -transaction.amount
            matches.append(transaction)

    used = min(max(spent, credited), benefit.amount)
    # Counting today, so the last day of a period reads "1 day left", not 0.
    days_left = (end - today).days + 1

    if used >= benefit.amount:
        status = STATUS_USED
    elif days_left <= hurry_days:
        status = STATUS_HURRY
    elif days_left <= due_soon_days:
        status = STATUS_DUE_SOON
    else:
        status = STATUS_OPEN

    return BenefitStatus(
        card=card,
        benefit=benefit,
        account_key=account_key,
        period_start=start,
        period_end=end,
        days_left=days_left,
        used=used,
        status=status,
        matches=tuple(sorted(matches, key=lambda item: item.date)),
    )


def evaluate(
    config: BenefitsConfig,
    account_keys: dict[str, str | None],
    transactions: list[Transaction],
    today: date,
) -> list[BenefitStatus]:
    """Evaluate every benefit on every card.

    `account_keys` maps a card key to the Lunch Money account it was matched to,
    or None when no account matched; such a card's benefits are reported as
    entirely unused rather than dropped, so a typo in the file is visible.
    """
    return [
        evaluate_benefit(
            card,
            benefit,
            account_keys.get(card.key),
            transactions,
            today,
            due_soon_days=config.due_soon_days,
            hurry_days=config.hurry_days,
        )
        for card in config.cards
        for benefit in card.benefits
    ]


# --- Transactions ------------------------------------------------------------


def transaction_from_api(raw: dict[str, Any]) -> Transaction | None:
    """Build a transaction from a Lunch Money v1 or v2 row, or None if unusable.

    v1 calls a manual account an `asset_id`; v2 calls it `manual_account_id`.
    Both map to the same account keys the rest of the integration uses.
    """
    try:
        day = date.fromisoformat(str(raw["date"])[:10])
        amount = Decimal(str(raw["amount"]))
    except (KeyError, ValueError, InvalidOperation):
        return None

    if plaid_id := raw.get("plaid_account_id"):
        account_key: str | None = f"plaid_{int(plaid_id)}"
    elif manual_id := raw.get("manual_account_id") or raw.get("asset_id"):
        account_key = f"manual_{int(manual_id)}"
    else:
        account_key = None

    return Transaction(
        date=day,
        amount=amount,
        payee=str(raw.get("payee") or ""),
        original_name=str(raw.get("original_name") or ""),
        account_key=account_key,
    )


# --- Configuration -----------------------------------------------------------


def _patterns(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise BenefitsConfigError(f"{where} must be a list of text")
    return tuple(item.strip().lower() for item in raw if item.strip())


def _parse_benefit(raw: Any, where: str) -> Benefit:
    if not isinstance(raw, dict):
        raise BenefitsConfigError(f"{where} must be a mapping")

    try:
        key = str(raw["key"]).strip()
        amount = Decimal(str(raw["amount"]))
        resets = str(raw["resets"]).strip().lower()
    except KeyError as err:
        raise BenefitsConfigError(f"{where} is missing {err.args[0]!r}") from err
    except InvalidOperation as err:
        raise BenefitsConfigError(f"{where}: amount must be a number") from err

    if resets not in RESETS:
        raise BenefitsConfigError(
            f"{where}: resets must be one of {', '.join(RESETS)}, not {resets!r}"
        )

    merchants = _patterns(raw.get("merchants"), f"{where}.merchants")
    credit_names = _patterns(raw.get("credit_names"), f"{where}.credit_names")
    if not merchants and not credit_names:
        raise BenefitsConfigError(
            f"{where} needs merchants or credit_names, or nothing can ever match it"
        )

    return Benefit(
        key=key,
        name=str(raw.get("name") or key),
        amount=amount,
        resets=resets,
        merchants=merchants,
        credit_names=credit_names,
        note=raw.get("note"),
    )


def _parse_anniversary(raw: Any, where: str) -> tuple[int, int] | None:
    if raw is None:
        return None
    try:
        month, day = (int(part) for part in str(raw).split("-"))
        date(2024, month, day)  # a leap year, so 02-29 is accepted
    except ValueError as err:
        raise BenefitsConfigError(
            f'{where}.anniversary must look like "03-15" (month-day)'
        ) from err
    return month, day


def load_catalog(card_id: str) -> dict[str, Any]:
    """Return a ready-made card definition shipped with the integration."""
    if not card_id.replace("_", "").isalnum():
        raise BenefitsConfigError(f"{card_id!r} is not a valid card id")
    path = CATALOG_DIR / f"{card_id}.yaml"
    if not path.is_file():
        known = ", ".join(sorted(item.stem for item in CATALOG_DIR.glob("*.yaml")))
        raise BenefitsConfigError(
            f"no ready-made card called {card_id!r}. Known cards: {known}. "
            "Describe it under `benefits:` instead."
        )
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _parse_card(raw: Any, index: int) -> Card:
    where = f"cards[{index}]"
    if not isinstance(raw, dict):
        raise BenefitsConfigError(f"{where} must be a mapping")

    account = raw.get("account")
    if not account:
        raise BenefitsConfigError(
            f"{where} needs `account`: the card's name or last four digits as "
            "Lunch Money shows it"
        )

    template: dict[str, Any] = {}
    if card_id := raw.get("card"):
        template = load_catalog(str(card_id))

    key = str(raw.get("key") or card_id or f"card_{index + 1}")
    skip = {str(item) for item in raw.get("skip") or []}

    benefits: dict[str, Benefit] = {}
    for position, item in enumerate(template.get("benefits") or []):
        benefit = _parse_benefit(item, f"catalog {card_id}.benefits[{position}]")
        benefits[benefit.key] = benefit
    # The user's own entries are added after the catalog's, so an entry with the
    # same key replaces the ready-made one — the way to correct a merchant list.
    for position, item in enumerate(raw.get("benefits") or []):
        benefit = _parse_benefit(item, f"{where}.benefits[{position}]")
        benefits[benefit.key] = benefit

    if unknown := sorted(skip - benefits.keys()):
        raise BenefitsConfigError(
            f"{where}.skip names unknown benefits: {', '.join(unknown)}"
        )

    return Card(
        key=key,
        name=str(raw.get("name") or template.get("name") or key),
        account=str(account),
        anniversary=_parse_anniversary(raw.get("anniversary"), where),
        benefits=tuple(b for k, b in benefits.items() if k not in skip),
    )


def parse_config(raw: Any) -> BenefitsConfig:
    """Validate a loaded benefits file."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise BenefitsConfigError("the benefits file must start with `cards:`")

    cards_raw = raw.get("cards") or []
    if not isinstance(cards_raw, list):
        raise BenefitsConfigError("`cards` must be a list")

    cards = tuple(_parse_card(item, index) for index, item in enumerate(cards_raw))

    seen: set[str] = set()
    for card in cards:
        if card.key in seen:
            raise BenefitsConfigError(
                f"two cards share the key {card.key!r}; give one a `key:` of its own"
            )
        seen.add(card.key)

    try:
        due_soon = int(raw.get("due_soon_days", DEFAULT_DUE_SOON_DAYS))
        hurry = int(raw.get("hurry_days", DEFAULT_HURRY_DAYS))
    except (TypeError, ValueError) as err:
        raise BenefitsConfigError(
            "due_soon_days and hurry_days must be numbers"
        ) from err

    return BenefitsConfig(cards=cards, due_soon_days=due_soon, hurry_days=hurry)


def load_config(path: Path) -> BenefitsConfig:
    """Read and validate a benefits file from disk."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as err:
        raise BenefitsConfigError(f"{path.name} is not valid YAML: {err}") from err
    return parse_config(raw)


# --- Accounts ----------------------------------------------------------------


def match_account(card: Card, accounts: list[tuple[str, list[str]]]) -> str | None:
    """Return the key of the account a card refers to, or None.

    `accounts` pairs each account key with the labels it can be called by.
    Matching is exact (ignoring case) rather than "contains", because "Gold"
    would otherwise happily match "Gold Delta SkyMiles" too.
    """
    wanted = card.account.strip().lower()
    for key, labels in accounts:
        if any(label and label.strip().lower() == wanted for label in labels):
            return key
    return None
