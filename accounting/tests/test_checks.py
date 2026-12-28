from datetime import timedelta

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from accounting.checks import charging_starts_after_settlement


class ChargingStartCheckTestCase(SimpleTestCase):
    def test_equal_start_dates_pass(self):
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT
        ):
            self.assertEqual(charging_starts_after_settlement(None), [])

    def test_charging_may_start_later(self):
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT
            + timedelta(days=1)
        ):
            self.assertEqual(charging_starts_after_settlement(None), [])

    def test_charging_before_settlement_is_an_error(self):
        with override_settings(
            ACCOUNTING_CHARGING_STARTS_AT=settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT
            - timedelta(seconds=1)
        ):
            errors = charging_starts_after_settlement(None)
        self.assertEqual([error.id for error in errors], ["accounting.E001"])
