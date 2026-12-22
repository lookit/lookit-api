"""Django system checks for the accounting settings."""

from django.conf import settings
from django.core.checks import Error, register


@register()
def charging_starts_after_settlement(app_configs, **kwargs):
    """accounting.E001: charging must not start before tally settlement does (P10).

    Responses created before ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT never settle, so a
    charging start earlier than that would leave responses that could never be charged.
    """
    charging = settings.ACCOUNTING_CHARGING_STARTS_AT
    settlement = settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT
    if charging < settlement:
        return [
            Error(
                f"ACCOUNTING_CHARGING_STARTS_AT ({charging.isoformat()}) is earlier than "
                f"ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT ({settlement.isoformat()}).",
                hint=(
                    "Responses created before tally settlement starts never settle, so "
                    "they could never be charged. Set the two equal, or start charging "
                    "later."
                ),
                id="accounting.E001",
            )
        ]
    return []
