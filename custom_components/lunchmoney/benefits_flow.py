"""The "which card is which" screens, shared by first setup and Configure.

Each credit card account gets a dropdown of known cards. The field label is the
account's own name rather than a translation key, because the fields are the
user's accounts and there is no fixed set of them to translate.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.helpers.selector import (
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .benefits import (
    DEFAULT_DUE_SOON_DAYS,
    DEFAULT_HURRY_DAYS,
    CardDefinition,
    guess_card,
    parse_anniversary,
)
from .const import (
    BENEFIT_NOT_TRACKED,
    BENEFITS_FILE,
    CONF_DUE_SOON_DAYS,
    CONF_HURRY_DAYS,
)
from .models import LunchMoneyAccount

README_URL = "https://github.com/plain-and-simple/lunchmoney-ha#card-benefits-beta"

SUPPORT_EMAIL = "help@plainandsimple.app"

PLACEHOLDERS = {
    "file": BENEFITS_FILE,
    "readme_url": README_URL,
    "support_email": SUPPORT_EMAIL,
}


def credit_card_labels(accounts: dict[str, LunchMoneyAccount]) -> dict[str, str]:
    """Return a unique, readable label for every credit card account.

    The label doubles as the form field's key, so two cards with the same name
    get their last four digits (or, failing that, their id) to tell them apart.
    """
    cards = sorted(
        (
            (key, account)
            for key, account in accounts.items()
            if account.account_type == "credit"
        ),
        key=lambda item: item[1].friendly_name.lower(),
    )

    labels: dict[str, str] = {}
    used: set[str] = set()
    for key, account in cards:
        label = account.friendly_name
        if account.mask:
            label = f"{label} ••{account.mask}"
        if label in used:
            label = f"{label} ({key})"
        used.add(label)
        labels[key] = label
    return labels


def card_label(definition: CardDefinition) -> str:
    """Return a card's dropdown name: "Amex Gold ($325/yr)".

    The fee is in the name because people often know a card by it, and it
    tells apart cards from one issuer with similar names.
    """
    label = definition.name
    if (fee := definition.annual_fee) is not None:
        label = f"{label} (no annual fee)" if fee == 0 else f"{label} (${fee:,.0f}/yr)"
    if definition.custom:
        label = f"{label} (your file)"
    return label


def card_options(definitions: dict[str, CardDefinition]) -> list[SelectOptionDict]:
    """Return the dropdown entries: not tracked first, then cards by name."""
    options = [SelectOptionDict(value=BENEFIT_NOT_TRACKED, label="Not tracked")]
    for definition in sorted(definitions.values(), key=lambda d: d.name.lower()):
        options.append(
            SelectOptionDict(value=definition.id, label=card_label(definition))
        )
    return options


def cards_schema(
    accounts: dict[str, LunchMoneyAccount],
    labels: dict[str, str],
    definitions: dict[str, CardDefinition],
    current: dict[str, str] | None,
    *,
    windows: dict[str, Any] | None = None,
) -> vol.Schema:
    """Build the card-per-account form.

    `current` is the saved choice, or None the first time — the only time a
    guess is offered. Once the user has saved the screen, an account left on
    "Not tracked" stays that way rather than being re-guessed every visit.
    """
    selector = SelectSelector(
        SelectSelectorConfig(
            options=card_options(definitions), mode=SelectSelectorMode.DROPDOWN
        )
    )

    fields: dict[Any, Any] = {}
    for key, label in labels.items():
        account = accounts[key]
        if current is None:
            default = guess_card(
                definitions,
                account.institution_name,
                [account.name, account.display_name],
            )
        else:
            default = current.get(key)
        if default not in definitions:
            default = BENEFIT_NOT_TRACKED
        fields[vol.Required(label, default=default)] = selector

    if windows is not None:
        for name, fallback in (
            (CONF_DUE_SOON_DAYS, DEFAULT_DUE_SOON_DAYS),
            (CONF_HURRY_DAYS, DEFAULT_HURRY_DAYS),
        ):
            fields[vol.Required(name, default=windows.get(name, fallback))] = (
                NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=365,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="days",
                    )
                )
            )

    return vol.Schema(fields)


def parse_cards(user_input: dict[str, Any], labels: dict[str, str]) -> dict[str, str]:
    """Return {account key: card id} for every account given a card."""
    return {
        key: user_input[label]
        for key, label in labels.items()
        if user_input.get(label, BENEFIT_NOT_TRACKED) != BENEFIT_NOT_TRACKED
    }


def needs_anniversary(
    assignments: dict[str, str], definitions: dict[str, CardDefinition]
) -> list[str]:
    """Return the accounts whose chosen card has a card-year benefit."""
    return [
        key
        for key, card_id in assignments.items()
        if (definition := definitions.get(card_id)) and definition.needs_anniversary
    ]


def anniversaries_schema(
    keys: list[str], labels: dict[str, str], current: dict[str, str]
) -> vol.Schema:
    """Build the optional anniversary date picker per card.

    Only month and day matter. A stored "MM-DD" is shown against a fixed leap
    year so 29 February round-trips.
    """
    fields: dict[Any, Any] = {}
    for key in keys:
        saved = parse_anniversary(current.get(key))
        suggested = f"2024-{saved[0]:02d}-{saved[1]:02d}" if saved else None
        fields[
            vol.Optional(labels[key], description={"suggested_value": suggested})
        ] = DateSelector()
    return vol.Schema(fields)


def parse_anniversaries(
    user_input: dict[str, Any], keys: list[str], labels: dict[str, str]
) -> dict[str, str]:
    """Return {account key: "MM-DD"} for every date the user filled in."""
    result: dict[str, str] = {}
    for key in keys:
        if parsed := parse_anniversary(user_input.get(labels[key])):
            result[key] = f"{parsed[0]:02d}-{parsed[1]:02d}"
    return result
