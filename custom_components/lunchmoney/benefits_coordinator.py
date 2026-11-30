"""Poll card transactions on a slow schedule and judge every benefit.

Separate from the balance coordinator on purpose. Balances are worth checking
every few minutes; whether a monthly credit has been used is not, and a year of
transactions per card is a heavier request than two account lists. Keeping the
two apart also means a problem with benefits can never take balances down with
it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import LunchMoneyAuthError, LunchMoneyError
from .benefits import (
    ANNIVERSARY_MISMATCH,
    DEFAULT_DUE_SOON_DAYS,
    DEFAULT_HURRY_DAYS,
    RESETS_CARD_YEAR,
    AnniversaryCheck,
    BenefitsConfig,
    BenefitsConfigError,
    BenefitStatus,
    CardDefinition,
    Transaction,
    build_config,
    check_anniversary,
    evaluate,
    fetch_start,
    find_annual_fee,
    load_definitions,
    transaction_from_api,
)
from .const import (
    BENEFITS_FILE,
    BENEFITS_SCAN_INTERVAL_HOURS,
    CONF_BENEFIT_ANNIVERSARIES,
    CONF_BENEFIT_CARDS,
    CONF_DUE_SOON_DAYS,
    CONF_HURRY_DAYS,
    DOMAIN,
)

if TYPE_CHECKING:
    from .coordinator import LunchMoneyConfigEntry, LunchMoneyCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BenefitsSnapshot:
    """The result of one benefits refresh."""

    statuses: dict[str, BenefitStatus]
    # Cards chosen in the setup screen whose definition has since gone — a
    # custom card deleted from the file. Reported, because the user needs to
    # either restore it or untick it.
    missing_cards: list[str]
    due_soon_days: int
    hurry_days: int
    # Per card key, for cards with a card-year benefit: does the anniversary
    # agree with the last annual fee?
    anniversary_checks: dict[str, AnniversaryCheck] = field(default_factory=dict)


def custom_cards_path(hass: HomeAssistant) -> Path:
    """Return where the optional file of the user's own cards lives."""
    return Path(hass.config.path(BENEFITS_FILE))


async def async_load_definitions(hass: HomeAssistant) -> dict[str, CardDefinition]:
    """Load ready-made and custom cards without blocking the event loop."""
    return await hass.async_add_executor_job(load_definitions, custom_cards_path(hass))


def benefits_enabled(entry: LunchMoneyConfigEntry) -> bool:
    """Return whether the user has assigned any card to track."""
    return bool(entry.options.get(CONF_BENEFIT_CARDS))


class LunchMoneyBenefitsCoordinator(DataUpdateCoordinator[BenefitsSnapshot]):
    """Fetch the chosen cards' transactions and evaluate their benefits."""

    def __init__(self, hass: HomeAssistant, balances: LunchMoneyCoordinator) -> None:
        """Share the balance coordinator's API client and account list."""
        self.balances = balances
        super().__init__(
            hass,
            _LOGGER,
            config_entry=balances.config_entry,
            name=f"{DOMAIN}_benefits",
            update_interval=timedelta(hours=BENEFITS_SCAN_INTERVAL_HOURS),
        )

    async def _async_update_data(self) -> BenefitsSnapshot:
        """Run one full evaluation."""
        options = self.config_entry.options

        # Re-read on every refresh so an edit to the custom cards file takes
        # effect on the next update without restarting Home Assistant.
        try:
            definitions = await async_load_definitions(self.hass)
        except BenefitsConfigError as err:
            _LOGGER.error("Problem in %s: %s", BENEFITS_FILE, err)
            raise UpdateFailed(f"Problem in {BENEFITS_FILE}: {err}") from err

        config, missing = build_config(
            options.get(CONF_BENEFIT_CARDS) or {},
            options.get(CONF_BENEFIT_ANNIVERSARIES) or {},
            definitions,
            due_soon_days=int(options.get(CONF_DUE_SOON_DAYS, DEFAULT_DUE_SOON_DAYS)),
            hurry_days=int(options.get(CONF_HURRY_DAYS, DEFAULT_HURRY_DAYS)),
        )
        if missing:
            _LOGGER.warning(
                "Card benefits are set up for %s, which is no longer defined."
                " Restore it in %s or stop tracking it under Configure",
                ", ".join(missing),
                BENEFITS_FILE,
            )

        accounts = self.balances.data or {}
        today = dt_util.now().date()

        transactions: list[Transaction] = []
        # Lunch Money should never return one transaction for two accounts, but
        # counting a $7 credit twice would wrongly mark it used, so be sure.
        seen: set[object] = set()
        try:
            # One card at a time rather than all at once: the rate limit is per
            # minute, and finishing a few seconds later costs nobody anything.
            for key in sorted({card.account_key for card in config.cards}):
                if (account := accounts.get(key)) is None:
                    # Closed or gone; its benefits read as unused, which is true.
                    continue
                rows = await self.balances.api.async_get_transactions(
                    account, fetch_start(config, key, today), today
                )
                for row in rows:
                    if (row_id := row.get("id")) is not None:
                        if row_id in seen:
                            continue
                        seen.add(row_id)
                    if (item := transaction_from_api(row)) is not None:
                        transactions.append(item)
        except LunchMoneyAuthError as err:
            raise ConfigEntryAuthFailed(
                "Lunch Money rejected the access token"
            ) from err
        except LunchMoneyError as err:
            raise UpdateFailed(f"Could not fetch transactions: {err}") from err

        statuses = evaluate(config, transactions, today)

        checks = {
            card.key: check_anniversary(
                card.anniversary, find_annual_fee(transactions, card.account_key)
            )
            for card in config.cards
            if any(benefit.resets == RESETS_CARD_YEAR for benefit in card.benefits)
        }
        async_update_anniversary_issues(self.hass, self.config_entry, config, checks)

        return BenefitsSnapshot(
            statuses={status.key: status for status in statuses},
            missing_cards=missing,
            due_soon_days=config.due_soon_days,
            hurry_days=config.hurry_days,
            anniversary_checks=checks,
        )


@callback
def async_update_anniversary_issues(
    hass: HomeAssistant,
    entry: LunchMoneyConfigEntry,
    config: BenefitsConfig,
    checks: dict[str, AnniversaryCheck],
) -> None:
    """Raise a Repairs notice for each card whose anniversary looks wrong.

    A wrong anniversary quietly shifts every card-year period, so it gets a
    notice in Settings → Repairs rather than only an attribute. The notice
    goes away by itself once the date is corrected under Configure.
    """
    names = {card.key: card.name for card in config.cards}
    prefix = f"anniversary_{entry.entry_id}_"

    for card_key, check in checks.items():
        issue_id = f"{prefix}{card_key}"
        if check.status == ANNIVERSARY_MISMATCH and check.fee is not None:
            card = next(c for c in config.cards if c.key == card_key)
            month, day = card.anniversary or (1, 1)
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="anniversary_mismatch",
                translation_placeholders={
                    "card": names[card_key],
                    "anniversary": _month_day(date(2024, month, day)),
                    "fee_amount": f"{check.fee.amount:.2f}",
                    "fee_date": check.fee.date.isoformat(),
                    "suggested": _month_day(check.fee.date),
                },
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    # Cards no longer tracked, or no longer card-year, lose their notice too.
    for issue in list(ir.async_get(hass).issues.values()):
        if (
            issue.domain == DOMAIN
            and issue.issue_id.startswith(prefix)
            and issue.issue_id.removeprefix(prefix) not in checks
        ):
            ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def _month_day(day: date) -> str:
    """Return "October 1" without relying on platform-specific strftime flags."""
    return f"{day:%B} {day.day}"
