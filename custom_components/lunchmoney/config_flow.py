"""Config flow for the Lunch Money integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    LunchMoneyApi,
    LunchMoneyAuthError,
    LunchMoneyError,
    LunchMoneyRateLimitError,
)
from .benefits import (
    ANNIVERSARY_MISMATCH,
    DEFAULT_DUE_SOON_DAYS,
    DEFAULT_HURRY_DAYS,
    BenefitsConfigError,
    CardDefinition,
)
from .benefits_coordinator import async_load_definitions
from .benefits_flow import (
    PLACEHOLDERS,
    anniversaries_schema,
    cards_schema,
    credit_card_labels,
    needs_anniversary,
    parse_anniversaries,
    parse_cards,
)
from .const import (
    API_VERSION_AUTO,
    API_VERSIONS,
    CONF_ACCOUNT_ID,
    CONF_API_KEY,
    CONF_API_VERSION,
    CONF_BENEFIT_ANNIVERSARIES,
    CONF_BENEFIT_CARDS,
    CONF_BUDGET_NAME,
    CONF_DUE_SOON_DAYS,
    CONF_HURRY_DAYS,
    CONF_INCLUDE_CLOSED,
    CONF_PRIMARY_CURRENCY,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    LUNCH_MONEY_DEVELOPERS_URL,
    MAX_SCAN_INTERVAL_MINUTES,
    MIN_SCAN_INTERVAL_MINUTES,
)
from .models import LunchMoneyAccount

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_API_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
    }
)


class LunchMoneyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add one Lunch Money budget per config entry."""

    VERSION = 1

    def __init__(self) -> None:
        """Hold what the token step learned for the optional benefits steps."""
        self._api: LunchMoneyApi | None = None
        self._title = ""
        self._data: dict[str, Any] = {}
        self._accounts: dict[str, LunchMoneyAccount] = {}
        self._labels: dict[str, str] = {}
        self._definitions: dict[str, CardDefinition] = {}
        self._cards: dict[str, str] = {}
        self._anniversary_keys: list[str] = []

    async def _async_validate_token(
        self, token: str, errors: dict[str, str]
    ) -> dict[str, Any] | None:
        """Check a token against the live API and return the budget's identity.

        Doing a real call here rather than accepting any non-empty string means a
        mistyped token is caught while the user still has the real one on their
        clipboard, instead of surfacing later as a broken integration.
        """
        api = LunchMoneyApi(async_get_clientsession(self.hass), token)
        self._api = api

        try:
            user = await api.async_get_user()
        except LunchMoneyAuthError:
            errors["base"] = "invalid_auth"
        except LunchMoneyRateLimitError:
            errors["base"] = "rate_limited"
        except LunchMoneyError:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error validating the Lunch Money token")
            errors["base"] = "unknown"
        else:
            if not user.get("account_id"):
                # A token that authenticates but resolves to no budget cannot be
                # given a unique_id, and would silently allow duplicate entries.
                errors["base"] = "no_account"
                return None
            user[CONF_API_VERSION] = api.version
            return user

        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for an access token and confirm it works."""
        errors: dict[str, str] = {}

        if user_input is not None:
            token = user_input[CONF_API_KEY].strip()

            if not token:
                errors[CONF_API_KEY] = "invalid_auth"
            elif (user := await self._async_validate_token(token, errors)) is not None:
                # The budget's account_id, not the person's user id: a shared
                # household budget must not be addable twice from two logins.
                await self.async_set_unique_id(str(user[CONF_ACCOUNT_ID]))
                self._abort_if_unique_id_configured()

                self._title = user[CONF_BUDGET_NAME]
                self._data = {
                    CONF_API_KEY: token,
                    CONF_API_VERSION: user[CONF_API_VERSION],
                    CONF_ACCOUNT_ID: user[CONF_ACCOUNT_ID],
                    CONF_BUDGET_NAME: user[CONF_BUDGET_NAME],
                    CONF_PRIMARY_CURRENCY: user[CONF_PRIMARY_CURRENCY],
                }
                return await self._async_offer_benefits()

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
            description_placeholders={"developers_url": LUNCH_MONEY_DEVELOPERS_URL},
        )

    async def _async_offer_benefits(self) -> ConfigFlowResult:
        """Offer card benefit tracking, or finish if there is nothing to offer.

        Anything going wrong here finishes setup instead of blocking it: the
        token already works, and benefits can be set up later under Configure.
        """
        assert self._api is not None
        try:
            self._accounts = await self._api.async_get_accounts()
            self._definitions = await async_load_definitions(self.hass)
        except (LunchMoneyError, BenefitsConfigError) as err:
            _LOGGER.info("Skipping the card benefits step: %s", err)
            return self._async_finish()
        except Exception:
            # A beta feature must never be the reason setup fails.
            _LOGGER.exception("Unexpected error preparing the card benefits step")
            return self._async_finish()

        self._labels = credit_card_labels(self._accounts)
        if not self._labels:
            return self._async_finish()
        return await self.async_step_benefits()

    async def async_step_benefits(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask which card each credit card account is (beta, optional)."""
        if user_input is not None:
            self._cards = parse_cards(user_input, self._labels)
            self._anniversary_keys = needs_anniversary(self._cards, self._definitions)
            if self._anniversary_keys:
                return await self.async_step_anniversaries()
            return self._async_finish()

        return self.async_show_form(
            step_id="benefits",
            data_schema=cards_schema(
                self._accounts, self._labels, self._definitions, None
            ),
            description_placeholders=PLACEHOLDERS,
        )

    async def async_step_anniversaries(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask when each card year starts, for credits that reset then."""
        if user_input is not None:
            return self._async_finish(
                parse_anniversaries(user_input, self._anniversary_keys, self._labels)
            )

        return self.async_show_form(
            step_id="anniversaries",
            data_schema=anniversaries_schema(self._anniversary_keys, self._labels, {}),
            # No transactions have been read yet at first setup, so there is
            # no annual fee to compare against. Configure shows one later.
            description_placeholders={"fee_hints": ""},
        )

    @callback
    def _async_finish(
        self, anniversaries: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Create the entry, with benefit choices if any were made."""
        options: dict[str, Any] = {}
        if self._labels:
            # Saved even when empty, so Configure knows the user has seen the
            # screen and stops pre-guessing cards they chose not to track.
            options[CONF_BENEFIT_CARDS] = self._cards
            options[CONF_BENEFIT_ANNIVERSARIES] = anniversaries or {}
        return self.async_create_entry(
            title=self._title, data=self._data, options=options
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start over when the stored token stops working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Swap in a fresh token without losing the entry's history.

        Deleting and re-adding the integration would work, but it would orphan
        every entity's recorded history — which for balance sensors is the whole
        point of having them.
        """
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            token = user_input[CONF_API_KEY].strip()

            if not token:
                errors[CONF_API_KEY] = "invalid_auth"
            elif (user := await self._async_validate_token(token, errors)) is not None:
                # Refuse a token belonging to a different budget. Accepting it
                # would leave every entity silently reporting another account's
                # money under the original entity IDs.
                await self.async_set_unique_id(str(user[CONF_ACCOUNT_ID]))
                self._abort_if_unique_id_mismatch(reason="wrong_account")

                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates={
                        CONF_API_KEY: token,
                        CONF_API_VERSION: user[CONF_API_VERSION],
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
            description_placeholders={
                "budget_name": reauth_entry.title,
                "developers_url": LUNCH_MONEY_DEVELOPERS_URL,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return LunchMoneyOptionsFlow()


class LunchMoneyOptionsFlow(OptionsFlow):
    """Tune polling and account filtering, and choose cards to track."""

    def __init__(self) -> None:
        """Hold state between the benefits steps."""
        self._labels: dict[str, str] = {}
        self._definitions: dict[str, CardDefinition] = {}
        self._cards: dict[str, str] = {}
        self._windows: dict[str, int] = {}
        self._anniversary_keys: list[str] = []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the two things that can be configured."""
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "benefits"]
        )

    async def async_step_benefits(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which card each credit card account is (beta)."""
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None or not coordinator.data:
            return self.async_abort(reason="not_loaded")

        if not self._definitions:
            try:
                self._definitions = await async_load_definitions(self.hass)
            except BenefitsConfigError as err:
                return self.async_abort(
                    reason="custom_cards_invalid",
                    description_placeholders={**PLACEHOLDERS, "error": str(err)},
                )

        accounts = coordinator.data
        self._labels = credit_card_labels(accounts)
        if not self._labels:
            return self.async_abort(reason="no_credit_cards")

        options = self.config_entry.options

        if user_input is not None:
            self._cards = parse_cards(user_input, self._labels)
            self._windows = {
                CONF_DUE_SOON_DAYS: int(user_input[CONF_DUE_SOON_DAYS]),
                CONF_HURRY_DAYS: int(user_input[CONF_HURRY_DAYS]),
            }
            self._anniversary_keys = needs_anniversary(self._cards, self._definitions)
            if self._anniversary_keys:
                return await self.async_step_anniversaries()
            return self._async_save_benefits({})

        return self.async_show_form(
            step_id="benefits",
            data_schema=cards_schema(
                accounts,
                self._labels,
                self._definitions,
                options.get(CONF_BENEFIT_CARDS),
                windows={
                    CONF_DUE_SOON_DAYS: options.get(
                        CONF_DUE_SOON_DAYS, DEFAULT_DUE_SOON_DAYS
                    ),
                    CONF_HURRY_DAYS: options.get(CONF_HURRY_DAYS, DEFAULT_HURRY_DAYS),
                },
            ),
            description_placeholders=PLACEHOLDERS,
        )

    async def async_step_anniversaries(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask when each card year starts, checked against each annual fee."""
        if user_input is not None:
            return self._async_save_benefits(
                parse_anniversaries(user_input, self._anniversary_keys, self._labels)
            )

        saved = dict(self.config_entry.options.get(CONF_BENEFIT_ANNIVERSARIES) or {})
        checks = {}
        coordinator = self.config_entry.runtime_data
        if coordinator.benefits is not None and coordinator.benefits.data:
            checks = coordinator.benefits.data.anniversary_checks

        hints: list[str] = []
        for key in self._anniversary_keys:
            check = checks.get(f"{key}_{self._cards[key]}")
            if check is None or check.fee is None:
                continue
            fee = check.fee
            line = (
                f"- **{self._labels[key]}**: ${fee.amount:.2f} annual fee posted"
                f" {fee.date.isoformat()}."
            )
            if check.status == ANNIVERSARY_MISMATCH:
                line += " ⚠️ That doesn't match the date saved below."
            hints.append(line)
            # Nothing saved yet: offer the fee date rather than an empty box.
            if key not in saved and check.suggested:
                saved[key] = check.suggested

        return self.async_show_form(
            step_id="anniversaries",
            data_schema=anniversaries_schema(
                self._anniversary_keys, self._labels, saved
            ),
            description_placeholders={
                "fee_hints": (
                    "**Annual fees found in Lunch Money** — the card year"
                    " usually starts on or just before this date:\n"
                    + "\n".join(hints)
                    + "\n\n"
                )
                if hints
                else ""
            },
        )

    @callback
    def _async_save_benefits(self, anniversaries: dict[str, str]) -> ConfigFlowResult:
        """Save benefit choices, keeping every other option as it was."""
        return self.async_create_entry(
            data={
                **self.config_entry.options,
                CONF_BENEFIT_CARDS: self._cards,
                CONF_BENEFIT_ANNIVERSARIES: anniversaries,
                **self._windows,
            }
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save polling and account options."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    # Benefit choices live in the same options dict, and saving
                    # replaces it whole, so they are carried over explicitly.
                    **self.config_entry.options,
                    # The selector hands back a float; timedelta(minutes=15.0)
                    # works but reads oddly in logs and diagnostics.
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    CONF_INCLUDE_CLOSED: user_input[CONF_INCLUDE_CLOSED],
                    CONF_API_VERSION: user_input[CONF_API_VERSION],
                }
            )

        options = self.config_entry.options

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=options.get(
                            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MINUTES
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL_MINUTES,
                            max=MAX_SCAN_INTERVAL_MINUTES,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="minutes",
                        )
                    ),
                    vol.Required(
                        CONF_INCLUDE_CLOSED,
                        default=options.get(CONF_INCLUDE_CLOSED, False),
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_API_VERSION,
                        default=options.get(
                            CONF_API_VERSION,
                            self.config_entry.data.get(
                                CONF_API_VERSION, API_VERSION_AUTO
                            ),
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=API_VERSIONS,
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key="api_version",
                        )
                    ),
                }
            ),
        )
