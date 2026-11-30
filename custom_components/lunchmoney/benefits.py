"""Card benefit tracking: which credits are still unused, and how long is left.

This module deliberately imports nothing from Home Assistant. It is plain logic
over plain data — card definitions, the user's account choices and a list of
transactions in, a list of benefit statuses out — so it can be tested on its
own and reused outside Home Assistant (a script, a GitHub Action, a web demo)
without dragging the integration along.

The model is small on purpose:

- A *benefit* is a fixed amount of value that resets on a schedule: $10 of Uber
  every month, $50 at Resy every half year, $50 of hotels every card year.
- A benefit is *used* by spending at a matching merchant on the right card, or
  by a statement credit with a matching name landing on that card.
- Whatever is left when the period ends is lost. The point of all this is to
  say so while there is still time to do something about it.

Nothing here tries to know every credit card. The integration ships a set of
ready-made card definitions (see `catalog/`). Anyone whose card is missing can
describe it in an optional `lunchmoney_benefits.yaml`, and it then appears in
the same list in the setup screen.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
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

# How a counted transaction relates to its benefit.
KIND_PURCHASE = "purchase"
KIND_CREDIT = "credit"

DEFAULT_DUE_SOON_DAYS = 30
DEFAULT_HURRY_DAYS = 5


class BenefitsConfigError(ValueError):
    """A card definition could not be understood.

    The message is written for the person who edits the file, because they are
    the one who will read it in the Home Assistant log.
    """


@dataclass(frozen=True, slots=True)
class CardDefinition:
    """What a kind of card offers, before anyone has said they hold one."""

    id: str
    name: str
    benefits: tuple[Benefit, ...]
    # Used to pre-select this card for an account in the setup screen. Every
    # list is lower-case substrings; all of `name_words` must appear in the
    # account's name and none of `exclude_words` may.
    institutions: tuple[str, ...] = ()
    name_words: tuple[str, ...] = ()
    exclude_words: tuple[str, ...] = ()
    custom: bool = False
    # Shown next to the name in the setup dropdown, because people often know
    # a card by its fee ("the $95 Sapphire"). None when the file leaves it out.
    annual_fee: Decimal | None = None
    # The issuer's public page listing the card's current benefits. Shown as
    # the "Visit" link on the card's device and as a sensor attribute.
    benefits_url: str | None = None

    @property
    def needs_anniversary(self) -> bool:
        """Return whether any benefit resets on the card anniversary."""
        return any(benefit.resets == RESETS_CARD_YEAR for benefit in self.benefits)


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
    # Months (1-12) worth a different amount than usual, for monthly benefits
    # only: Amex Platinum's Uber Cash is $15 a month but $35 in December.
    month_amounts: tuple[tuple[int, Decimal], ...] = ()

    def amount_for(self, period_start: date) -> Decimal:
        """Return what the benefit is worth in the period starting that day."""
        if self.resets == RESETS_MONTHLY:
            for month, amount in self.month_amounts:
                if month == period_start.month:
                    return amount
        return self.amount


@dataclass(frozen=True, slots=True)
class Card:
    """A card the user holds, tied to one Lunch Money account."""

    # `<account key>_<card id>`: stable for as long as the user keeps that card
    # on that account, which is what entity ids must survive.
    key: str
    name: str
    account_key: str
    anniversary: tuple[int, int] | None
    benefits: tuple[Benefit, ...]
    benefits_url: str | None = None


@dataclass(frozen=True, slots=True)
class BenefitsConfig:
    """Every card the user is tracking, and how early to warn."""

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
        """Return everything a merchant pattern is allowed to match, normalised."""
        return normalise_text(f"{self.payee} {self.original_name}")

    @property
    def duplicate_key(self) -> tuple[object, ...]:
        """Return what makes two rows the same purchase imported twice.

        Lunch Money sometimes imports one purchase twice: same day, same payee,
        same amount, same card, both cleared, but different transaction ids.
        """
        return (
            self.date,
            self.amount,
            self.account_key,
            normalise_text(self.payee or self.original_name),
        )


def normalise_text(text: str) -> str:
    """Lower-case and reduce punctuation to single spaces.

    Bank descriptors are written every which way — "UBER *TRIP", "Dunkin'",
    "WINE.COM" — so patterns and transactions are both reduced to the same
    plain form before comparing.
    """
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def pattern_matches(pattern: str, text: str) -> bool:
    """Return whether a normalised pattern appears in normalised text.

    Also tried with spaces removed, so "five guys" finds "FIVEGUYS 1234" and
    "southwest air" finds "SOUTHWESTAIR". Truncated descriptors ("SOUTHWES
    5262…") are handled by catalog patterns being short stems, not here.
    """
    if not pattern:
        return False
    if pattern in text:
        return True
    return pattern.replace(" ", "") in text.replace(" ", "")


@dataclass(frozen=True, slots=True)
class CountedTransaction:
    """A transaction that counted towards a benefit, and how."""

    transaction: Transaction
    kind: str  # KIND_PURCHASE or KIND_CREDIT


@dataclass(frozen=True, slots=True)
class BenefitStatus:
    """Where one benefit stands today."""

    card: Card
    benefit: Benefit
    period_start: date
    period_end: date
    days_left: int
    used: Decimal
    status: str
    # What the benefit is worth in this period; usually `benefit.amount`.
    amount: Decimal
    # Everything that matched in this period, oldest first, and which side —
    # purchases or credits — produced `used`.
    counted: tuple[CountedTransaction, ...] = field(default=())
    counted_by: str | None = None
    # Rows ignored as a second import of a purchase already counted.
    duplicates: tuple[Transaction, ...] = field(default=())

    @property
    def matches(self) -> tuple[Transaction, ...]:
        """Return the counted transactions themselves, oldest first."""
        return tuple(item.transaction for item in self.counted)

    @property
    def key(self) -> str:
        """Return an id unique across every tracked card."""
        return f"{self.card.key}_{self.benefit.key}"

    @property
    def remaining(self) -> Decimal:
        """Return how much of the benefit is still on the table."""
        return max(self.amount - self.used, Decimal(0))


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


# How far back to look for an annual fee: a year, plus slack for a fee that
# posts a few weeks after the anniversary.
FEE_LOOKBACK_DAYS = 400


def fetch_start(config: BenefitsConfig, account_key: str, today: date) -> date:
    """Return how far back one account's transactions are needed.

    Far enough for every benefit's current period, and for a card with a
    card-year benefit, far enough to find its last annual fee — which is how a
    wrong anniversary gets noticed.
    """
    starts = [today]
    for card in config.cards:
        if card.account_key != account_key:
            continue
        for benefit in card.benefits:
            starts.append(current_period(benefit.resets, today, card.anniversary)[0])
            if benefit.resets == RESETS_CARD_YEAR:
                starts.append(today - timedelta(days=FEE_LOOKBACK_DAYS))
    return min(starts)


# --- Evaluation --------------------------------------------------------------


def _matches(patterns: tuple[str, ...], transaction: Transaction) -> bool:
    text = transaction.search_text
    return any(pattern_matches(pattern, text) for pattern in patterns)


def evaluate_benefit(
    card: Card,
    benefit: Benefit,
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
    counted: list[CountedTransaction] = []
    duplicates: list[Transaction] = []
    seen: set[tuple[object, ...]] = set()

    for transaction in sorted(transactions, key=lambda item: item.date):
        if transaction.account_key != card.account_key:
            continue
        if not start <= transaction.date <= end:
            continue
        if transaction.amount > 0 and _matches(benefit.merchants, transaction):
            kind = KIND_PURCHASE
        elif transaction.amount < 0 and _matches(benefit.credit_names, transaction):
            kind = KIND_CREDIT
        else:
            continue

        # A second identical row is far more often a double import than two
        # identical purchases on one day. Erring this way can only under-count,
        # which shows as "unused" — a nudge, never a missed deadline.
        if transaction.duplicate_key in seen:
            duplicates.append(transaction)
            continue
        seen.add(transaction.duplicate_key)

        counted.append(CountedTransaction(transaction, kind))
        if kind == KIND_PURCHASE:
            spent += transaction.amount
        else:
            credited += -transaction.amount

    amount = benefit.amount_for(start)
    used = min(max(spent, credited), amount)
    if not counted:
        counted_by = None
    elif credited > spent:
        counted_by = KIND_CREDIT
    else:
        counted_by = KIND_PURCHASE
    # Counting today, so the last day of a period reads "1 day left", not 0.
    days_left = (end - today).days + 1

    if used >= amount:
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
        period_start=start,
        period_end=end,
        days_left=days_left,
        used=used,
        status=status,
        amount=amount,
        counted=tuple(counted),
        counted_by=counted_by,
        duplicates=tuple(duplicates),
    )


def evaluate(
    config: BenefitsConfig,
    transactions: list[Transaction],
    today: date,
) -> list[BenefitStatus]:
    """Evaluate every benefit on every card."""
    return [
        evaluate_benefit(
            card,
            benefit,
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


# --- Card definitions --------------------------------------------------------


def _patterns(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise BenefitsConfigError(f"{where} must be a list of text")
    return tuple(normalise_text(item) for item in raw if normalise_text(item))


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

    month_amounts = _month_amounts(raw.get("month_amounts"), resets, where)

    return Benefit(
        key=key,
        name=str(raw.get("name") or key),
        amount=amount,
        resets=resets,
        merchants=merchants,
        credit_names=credit_names,
        note=raw.get("note"),
        month_amounts=month_amounts,
    )


def _month_amounts(
    raw: Any, resets: str, where: str
) -> tuple[tuple[int, Decimal], ...]:
    """Validate `month_amounts`, a mapping of month number to amount."""
    if raw is None:
        return ()
    if resets != RESETS_MONTHLY:
        raise BenefitsConfigError(
            f"{where}: month_amounts only applies to benefits that reset monthly"
        )
    if not isinstance(raw, dict):
        raise BenefitsConfigError(
            f"{where}.month_amounts must map a month number to an amount, like 12: 35"
        )
    result: list[tuple[int, Decimal]] = []
    for month, amount in raw.items():
        try:
            month_number = int(month)
            value = Decimal(str(amount))
        except (TypeError, ValueError, InvalidOperation) as err:
            raise BenefitsConfigError(
                f"{where}.month_amounts: {month!r}: {amount!r} is not month: amount"
            ) from err
        if not 1 <= month_number <= 12:
            raise BenefitsConfigError(
                f"{where}.month_amounts: months are 1 to 12, not {month_number}"
            )
        result.append((month_number, value))
    return tuple(sorted(result))


def _benefits_url(raw: Any, where: str) -> str | None:
    if raw is None:
        return None
    url = str(raw).strip()
    if not url.startswith(("https://", "http://")):
        raise BenefitsConfigError(
            f"{where}: benefits_url must be a web address starting with https://"
        )
    return url


def _annual_fee(raw: Any, where: str) -> Decimal | None:
    if raw is None:
        return None
    try:
        fee = Decimal(str(raw))
    except InvalidOperation as err:
        raise BenefitsConfigError(f"{where}: annual_fee must be a number") from err
    if fee < 0:
        raise BenefitsConfigError(f"{where}: annual_fee cannot be negative")
    return fee


def _valid_id(raw: Any, where: str) -> str:
    card_id = str(raw or "").strip().lower()
    if not card_id or not card_id.replace("_", "").isalnum():
        raise BenefitsConfigError(
            f"{where} needs an `id` of letters, digits and underscores, like my_card"
        )
    return card_id


def parse_definition(
    raw: Any,
    where: str,
    *,
    custom: bool = False,
    base: CardDefinition | None = None,
) -> CardDefinition:
    """Validate one card definition.

    With `base`, the definition starts from that card: its benefits are kept,
    entries with the same `key` replace them, and `skip` removes them. That is
    how someone corrects one merchant list without copying a whole card.
    """
    if not isinstance(raw, dict):
        raise BenefitsConfigError(f"{where} must be a mapping")

    card_id = _valid_id(raw.get("id") or (base.id if base else None), where)

    benefits: dict[str, Benefit] = {b.key: b for b in base.benefits} if base else {}
    for position, item in enumerate(raw.get("benefits") or []):
        benefit = _parse_benefit(item, f"{where}.benefits[{position}]")
        benefits[benefit.key] = benefit

    skip = {str(item) for item in raw.get("skip") or []}
    if unknown := sorted(skip - benefits.keys()):
        raise BenefitsConfigError(
            f"{where}.skip names unknown benefits: {', '.join(unknown)}"
        )
    kept = tuple(benefit for key, benefit in benefits.items() if key not in skip)
    if not kept:
        raise BenefitsConfigError(f"{where} has no benefits")

    match = raw.get("match") or {}
    if not isinstance(match, dict):
        raise BenefitsConfigError(f"{where}.match must be a mapping")

    return CardDefinition(
        id=card_id,
        name=str(raw.get("name") or (base.name if base else card_id)),
        benefits=kept,
        institutions=_patterns(match.get("institution"), f"{where}.match.institution")
        or (base.institutions if base else ()),
        name_words=_patterns(match.get("name"), f"{where}.match.name")
        or (base.name_words if base else ()),
        exclude_words=_patterns(match.get("exclude"), f"{where}.match.exclude")
        or (base.exclude_words if base else ()),
        custom=custom,
        annual_fee=(
            _annual_fee(raw["annual_fee"], where)
            if "annual_fee" in raw
            else (base.annual_fee if base else None)
        ),
        benefits_url=(
            _benefits_url(raw["benefits_url"], where)
            if "benefits_url" in raw
            else (base.benefits_url if base else None)
        ),
    )


def load_catalog() -> dict[str, CardDefinition]:
    """Return every ready-made card shipped with the integration."""
    cards: dict[str, CardDefinition] = {}
    for path in sorted(CATALOG_DIR.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        raw.setdefault("id", path.stem)
        definition = parse_definition(raw, f"catalog/{path.name}")
        cards[definition.id] = definition
    return cards


def load_definitions(custom_path: Path | None = None) -> dict[str, CardDefinition]:
    """Return the ready-made cards plus any the user described themselves.

    The user's file is optional. A card in it with the same `id` as a
    ready-made one starts from that card (see `parse_definition`), so the file
    can both add cards and correct shipped ones.
    """
    cards = load_catalog()
    if custom_path is None or not custom_path.is_file():
        return cards

    try:
        raw = yaml.safe_load(custom_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as err:
        raise BenefitsConfigError(
            f"{custom_path.name} is not valid YAML: {err}"
        ) from err

    if raw is None:
        return cards
    if not isinstance(raw, dict) or not isinstance(raw.get("cards"), list):
        raise BenefitsConfigError(f"{custom_path.name} must start with `cards:`")

    for index, item in enumerate(raw["cards"]):
        where = f"{custom_path.name} cards[{index}]"
        base_id = str(item.get("id") or "").lower() if isinstance(item, dict) else ""
        definition = parse_definition(item, where, custom=True, base=cards.get(base_id))
        cards[definition.id] = definition
    return cards


# --- The user's choices ------------------------------------------------------


def parse_anniversary(raw: Any) -> tuple[int, int] | None:
    """Read a stored "MM-DD" anniversary, or a full date, or nothing."""
    if not raw:
        return None
    text = str(raw)
    if len(text) == 10:  # YYYY-MM-DD, as the date picker returns it
        text = text[5:]
    try:
        month, day = (int(part) for part in text.split("-"))
        date(2024, month, day)  # a leap year, so 02-29 is accepted
    except ValueError:
        return None
    return month, day


def build_config(
    assignments: dict[str, str],
    anniversaries: dict[str, str],
    definitions: dict[str, CardDefinition],
    *,
    due_soon_days: int = DEFAULT_DUE_SOON_DAYS,
    hurry_days: int = DEFAULT_HURRY_DAYS,
) -> tuple[BenefitsConfig, list[str]]:
    """Turn "this account is that card" choices into cards to track.

    Returns the config and the card ids that were chosen but no longer exist —
    a custom card removed from the file, say — so they can be reported rather
    than silently dropped.
    """
    cards: list[Card] = []
    missing: list[str] = []

    for account_key, card_id in sorted(assignments.items()):
        if (definition := definitions.get(card_id)) is None:
            missing.append(card_id)
            continue
        cards.append(
            Card(
                key=f"{account_key}_{definition.id}",
                name=definition.name,
                account_key=account_key,
                anniversary=parse_anniversary(anniversaries.get(account_key)),
                benefits=definition.benefits,
                benefits_url=definition.benefits_url,
            )
        )

    config = BenefitsConfig(
        cards=tuple(cards), due_soon_days=due_soon_days, hurry_days=hurry_days
    )
    return config, missing


def guess_card(
    definitions: dict[str, CardDefinition],
    institution: str | None,
    names: list[str | None],
) -> str | None:
    """Return the card an account most likely is, to pre-select it.

    Only a guess the user confirms, so it errs towards no answer: a definition
    without match words never guesses, and an exclude word wins over a match.
    """
    institution_text = normalise_text(institution or "")
    name_text = normalise_text(" ".join(name for name in names if name))
    everything = f"{institution_text} {name_text}"

    for definition in definitions.values():
        if not definition.name_words:
            continue
        if definition.institutions and not any(
            word in everything for word in definition.institutions
        ):
            continue
        if not all(word in name_text for word in definition.name_words):
            continue
        if any(word in name_text for word in definition.exclude_words):
            continue
        return definition.id
    return None


# --- Anniversary check -------------------------------------------------------

# How an annual fee is described on a statement. Normalised, like merchants.
ANNUAL_FEE_PATTERNS = ("annual fee", "annual membership", "membership fee")

# How far the saved anniversary may sit from the fee's posting date before it
# is flagged. Tight on purpose: a placeholder a few weeks off still shifts
# every card-year period. The notice says "check", not "wrong", because some
# issuers post the fee on the statement after the anniversary.
ANNIVERSARY_TOLERANCE_DAYS = 7

ANNIVERSARY_OK = "ok"
ANNIVERSARY_NOT_SET = "not_set"
ANNIVERSARY_MISMATCH = "mismatch"
ANNIVERSARY_NO_FEE = "no_fee_found"


@dataclass(frozen=True, slots=True)
class AnniversaryCheck:
    """Whether a card's anniversary agrees with its last annual fee."""

    status: str
    fee: Transaction | None = None

    @property
    def suggested(self) -> str | None:
        """Return the fee's month and day as "MM-DD", the likely anniversary."""
        if self.fee is None:
            return None
        return f"{self.fee.date.month:02d}-{self.fee.date.day:02d}"


def find_annual_fee(
    transactions: list[Transaction], account_key: str
) -> Transaction | None:
    """Return the most recent annual fee charged to an account, if any."""
    fees = [
        transaction
        for transaction in transactions
        if transaction.account_key == account_key
        and transaction.amount > 0
        and any(
            pattern_matches(pattern, transaction.search_text)
            for pattern in ANNUAL_FEE_PATTERNS
        )
    ]
    return max(fees, key=lambda item: item.date, default=None)


def _day_distance(a: tuple[int, int], b: tuple[int, int]) -> int:
    """Return how many days apart two month-days are, the short way round."""
    first = date(2024, *a).timetuple().tm_yday
    second = date(2024, *b).timetuple().tm_yday
    gap = abs(first - second)
    return min(gap, 366 - gap)


def check_anniversary(
    anniversary: tuple[int, int] | None, fee: Transaction | None
) -> AnniversaryCheck:
    """Compare a card's anniversary with the date its annual fee posted."""
    if fee is None:
        return AnniversaryCheck(
            ANNIVERSARY_NOT_SET if anniversary is None else ANNIVERSARY_NO_FEE
        )
    if anniversary is None:
        return AnniversaryCheck(ANNIVERSARY_NOT_SET, fee)
    fee_day = (fee.date.month, fee.date.day)
    if _day_distance(anniversary, fee_day) > ANNIVERSARY_TOLERANCE_DAYS:
        return AnniversaryCheck(ANNIVERSARY_MISMATCH, fee)
    return AnniversaryCheck(ANNIVERSARY_OK, fee)
