"""Poll card transactions on a slow schedule and judge every benefit.

Separate from the balance coordinator on purpose. Balances are worth checking
every few minutes; whether a monthly credit has been used is not, and a year of
transactions per card is a heavier request than two account lists. Keeping the
two apart also means a mistake in the benefits file can never take balances
down with it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import LunchMoneyAuthError, LunchMoneyError
from .benefits import (
    BenefitsConfigError,
    BenefitStatus,
    Transaction,
    earliest_period_start,
    evaluate,
    load_config,
    match_account,
    transaction_from_api,
)
from .const import BENEFITS_FILE, BENEFITS_SCAN_INTERVAL_HOURS, DOMAIN

if TYPE_CHECKING:
    from .coordinator import LunchMoneyCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BenefitsSnapshot:
    """The result of one benefits refresh."""

    statuses: dict[str, BenefitStatus]
    # Cards whose `account:` matched nothing in Lunch Money. Reported rather
    # than dropped, because the fix is a one-word edit the user needs to know
    # to make.
    unmatched_cards: list[str]
    due_soon_days: int
    hurry_days: int


def benefits_path(hass: HomeAssistant) -> Path:
    """Return where the user's benefits file lives."""
    return Path(hass.config.path(BENEFITS_FILE))


class LunchMoneyBenefitsCoordinator(DataUpdateCoordinator[BenefitsSnapshot]):
    """Read the benefits file, fetch the matching cards' transactions, evaluate."""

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
        path = benefits_path(self.hass)

        # Re-read on every refresh so an edit takes effect on the next update
        # (or the refresh button) without restarting Home Assistant.
        try:
            config = await self.hass.async_add_executor_job(load_config, path)
        except FileNotFoundError as err:
            raise UpdateFailed(f"{path.name} has been removed") from err
        except BenefitsConfigError as err:
            _LOGGER.error("Problem in %s: %s", path.name, err)
            raise UpdateFailed(f"Problem in {path.name}: {err}") from err

        accounts = self.balances.data or {}
        labels = [
            (
                key,
                [
                    account.name,
                    account.display_name,
                    account.friendly_name,
                    account.mask,
                ],
            )
            for key, account in accounts.items()
        ]

        account_keys = {card.key: match_account(card, labels) for card in config.cards}
        unmatched = [card.name for card in config.cards if not account_keys[card.key]]
        if unmatched:
            _LOGGER.warning(
                "No Lunch Money account matches %s in %s. Known accounts: %s",
                ", ".join(unmatched),
                path.name,
                ", ".join(sorted(a.friendly_name for a in accounts.values())),
            )

        today = dt_util.now().date()
        start = earliest_period_start(config, today)

        transactions: list[Transaction] = []
        try:
            # One card at a time rather than all at once: the rate limit is per
            # minute, and finishing a few seconds later costs nobody anything.
            for key in sorted({key for key in account_keys.values() if key}):
                rows = await self.balances.api.async_get_transactions(
                    accounts[key], start, today
                )
                transactions.extend(
                    item
                    for row in rows
                    if (item := transaction_from_api(row)) is not None
                )
        except LunchMoneyAuthError as err:
            raise ConfigEntryAuthFailed(
                "Lunch Money rejected the access token"
            ) from err
        except LunchMoneyError as err:
            raise UpdateFailed(f"Could not fetch transactions: {err}") from err

        statuses = evaluate(config, account_keys, transactions, today)

        return BenefitsSnapshot(
            statuses={status.key: status for status in statuses},
            unmatched_cards=unmatched,
            due_soon_days=config.due_soon_days,
            hurry_days=config.hurry_days,
        )
