"""Sensors for card benefits: one per benefit, plus two "act now" roll-ups.

Each benefit sensor sits on the card's own account device, next to its balance,
so "Amex Gold" in the device list shows both what is owed and what is still
unclaimed. The two roll-ups sit on the budget's hub device and are what
automations should watch: "Benefits due soon" and "Benefits: hurry up".
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .benefits import (
    RESETS_CARD_YEAR,
    STATUS_DUE_SOON,
    STATUS_HURRY,
    STATUSES,
    BenefitStatus,
    Transaction,
)
from .benefits_coordinator import LunchMoneyBenefitsCoordinator
from .const import CONF_BENEFIT_CARDS
from .coordinator import LunchMoneyConfigEntry
from .entity import account_device_identifier, hub_device_info


@callback
def async_setup_benefit_sensors(
    entry: LunchMoneyConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add benefit sensors now, and again for benefits added to the file later."""
    _async_clear_untracked_links(entry)

    benefits = entry.runtime_data.benefits
    if benefits is None:
        return

    async_add_entities(
        [
            LunchMoneyBenefitSummarySensor(benefits, "benefits_due_soon"),
            LunchMoneyBenefitSummarySensor(benefits, "benefits_hurry"),
        ]
    )

    known: set[str] = set()

    @callback
    def _async_add_new_benefits() -> None:
        if benefits.data is None:
            return
        new = [
            LunchMoneyBenefitSensor(benefits, status)
            for key, status in benefits.data.statuses.items()
            if key not in known
        ]
        known.update(sensor.benefit_key for sensor in new)
        if new:
            async_add_entities(new)

    _async_add_new_benefits()
    entry.async_on_unload(benefits.async_add_listener(_async_add_new_benefits))


@callback
def _async_clear_untracked_links(entry: LunchMoneyConfigEntry) -> None:
    """Remove the benefits link from accounts no longer tracked as a card.

    Tracked cards get their link from their benefit sensors' device info.
    Untracking a card removes those sensors but would leave the link behind.
    """
    balances = entry.runtime_data
    tracked = set(entry.options.get(CONF_BENEFIT_CARDS) or {})
    registry = dr.async_get(balances.hass)
    for key in balances.data or {}:
        if key in tracked:
            continue
        device = registry.async_get_device(
            identifiers={account_device_identifier(balances, key)}
        )
        if device is not None and device.configuration_url:
            registry.async_update_device(device.id, configuration_url=None)


def _money(value: Any) -> float:
    return round(float(value), 2)


# Attributes are stored on every state change, so the lists are capped. A
# monthly credit rarely has more than a handful of matches.
MAX_LISTED = 25


def _transaction_row(transaction: Transaction, kind: str | None = None) -> dict:
    row: dict[str, Any] = {
        "date": transaction.date.isoformat(),
        "payee": transaction.payee or transaction.original_name,
        "amount": _money(abs(transaction.amount)),
    }
    if kind is not None:
        row["kind"] = kind
    return row


def _summary_row(status: BenefitStatus) -> dict[str, Any]:
    """Return the short form of a benefit used in the roll-up lists."""
    return {
        "card": status.card.name,
        "benefit": status.benefit.name,
        "remaining": _money(status.remaining),
        "days_left": status.days_left,
        "expires": status.period_end.isoformat(),
    }


class LunchMoneyBenefitSensor(
    CoordinatorEntity[LunchMoneyBenefitsCoordinator], SensorEntity
):
    """Where one benefit stands: used, open, due soon, or hurry."""

    _attr_has_entity_name = True
    _attr_translation_key = "benefit"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUSES
    _attr_icon = "mdi:ticket-percent-outline"

    def __init__(
        self, coordinator: LunchMoneyBenefitsCoordinator, status: BenefitStatus
    ) -> None:
        """Attach to the card's own account device."""
        super().__init__(coordinator)
        balances = coordinator.balances
        self.benefit_key = status.key

        self._attr_unique_id = f"{balances.config_entry.entry_id}_benefit_{status.key}"

        # Benefit names come from the card definition, not translations.
        self._attr_name = status.benefit.name
        self._attr_device_info = DeviceInfo(
            identifiers={account_device_identifier(balances, status.card.account_key)},
            # The "Visit" link on the card's device page.
            configuration_url=status.card.benefits_url,
        )

    @property
    def _status(self) -> BenefitStatus | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.statuses.get(self.benefit_key)

    @property
    def available(self) -> bool:
        """Go unavailable, not missing, when a benefit leaves the file."""
        return super().available and self._status is not None

    @property
    def native_value(self) -> str | None:
        """Return the benefit's status."""
        if (status := self._status) is None:
            return None
        return status.status

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the numbers behind the status."""
        if (status := self._status) is None:
            return None

        attributes: dict[str, Any] = {
            "card": status.card.name,
            "amount": _money(status.amount),
            "used": _money(status.used),
            "remaining": _money(status.remaining),
            "days_left": status.days_left,
            "period_start": status.period_start.isoformat(),
            "period_end": status.period_end.isoformat(),
            "resets": status.benefit.resets,
            "benefits_url": status.card.benefits_url,
            "last_used": (
                status.matches[-1].date.isoformat() if status.matches else None
            ),
            # What counted towards this benefit in the current period, so a
            # missed merchant or a wrong period start is visible right here.
            # `counted_by` says whether purchases or statement credits set
            # `used`; each row is labelled `purchase` or `credit`.
            "counted_by": status.counted_by,
            "transactions": [
                _transaction_row(item.transaction, item.kind)
                for item in status.counted[-MAX_LISTED:]
            ],
            "duplicates_ignored": [
                _transaction_row(item) for item in status.duplicates[-MAX_LISTED:]
            ],
        }
        if status.benefit.resets == RESETS_CARD_YEAR:
            attributes["anniversary_set"] = status.card.anniversary is not None
            anniversary = status.card.anniversary
            attributes["anniversary"] = (
                f"{anniversary[0]:02d}-{anniversary[1]:02d}" if anniversary else None
            )
            check = self.coordinator.data.anniversary_checks.get(status.card.key)
            if check is not None:
                # ok, mismatch, not_set or no_fee_found. A mismatch also
                # raises a notice in Settings → Repairs.
                attributes["anniversary_check"] = check.status
                attributes["last_annual_fee"] = (
                    _transaction_row(check.fee) if check.fee else None
                )
                attributes["suggested_anniversary"] = check.suggested
        if status.benefit.note:
            attributes["note"] = status.benefit.note
        return attributes


class LunchMoneyBenefitSummarySensor(
    CoordinatorEntity[LunchMoneyBenefitsCoordinator], SensorEntity
):
    """How many benefits need attention, and which ones.

    `benefits_due_soon` counts every unused benefit expiring within the due-soon
    window (30 days unless the file says otherwise), hurry-ups included, so it
    is the complete to-do list. `benefits_hurry` is the subset inside the final
    few days.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: LunchMoneyBenefitsCoordinator, key: str) -> None:
        """Attach to the hub device."""
        super().__init__(coordinator)
        balances = coordinator.balances
        self._key = key
        self._wanted = (
            {STATUS_HURRY}
            if key == "benefits_hurry"
            else {STATUS_HURRY, STATUS_DUE_SOON}
        )
        self._attr_unique_id = f"{balances.config_entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_icon = (
            "mdi:alarm-light-outline"
            if key == "benefits_hurry"
            else "mdi:calendar-alert"
        )
        self._attr_native_unit_of_measurement = "benefits"
        self._currency = balances.primary_currency
        self._attr_device_info = hub_device_info(balances)

    def _selected(self) -> list[BenefitStatus]:
        if self.coordinator.data is None:
            return []
        return sorted(
            (
                status
                for status in self.coordinator.data.statuses.values()
                if status.status in self._wanted
            ),
            key=lambda status: (status.days_left, status.card.name),
        )

    @property
    def native_value(self) -> int | None:
        """Return how many benefits are in this list."""
        if self.coordinator.data is None:
            return None
        return len(self._selected())

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the list itself, soonest first, ready for a notification."""
        if (data := self.coordinator.data) is None:
            return None
        selected = self._selected()
        return {
            "benefits": [_summary_row(status) for status in selected],
            "total_remaining": _money(sum(s.remaining for s in selected)),
            "currency": self._currency,
            "window_days": (
                data.hurry_days if self._key == "benefits_hurry" else data.due_soon_days
            ),
            "missing_cards": data.missing_cards,
        }
