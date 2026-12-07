from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from orders import reservation_pricing


class HourlyCompletionPricingTest(SimpleTestCase):
    def test_seconds_on_both_sides_of_store_threshold(self):
        billable = reservation_pricing.early_completion_seconds
        for bought, actual, expected in (
            (3600, 1, 1800),
            (3600, 2699, 1800),
            (3600, 2700, 3600),
            (7200, 3600, 3600),
            (7200, 5700, 5400),
            (7200, 6299, 5400),
            (7200, 6300, 7200),
            (7200, 8400, 7200),
        ):
            with self.subTest(bought=bought, actual=actual):
                self.assertEqual(billable(bought, actual), expected)
        self.assertEqual(billable(7200, 5999, threshold_seconds=2400), 5400)
        self.assertEqual(billable(7200, 6000, threshold_seconds=2400), 7200)

    def test_invalid_purchase_actual_duration_and_configuration(self):
        billable = reservation_pricing.early_completion_seconds
        for bought, actual, threshold in (
            (0, 1, 2700), (5400, 1000, 2700), (3600, 0, 2700), (3600, True, 2700),
            (3600, 2699.9, 2700), (3600, 2700, 0), (3600, 2700, 3600),
        ):
            with self.subTest(bought=bought, actual=actual, threshold=threshold):
                with self.assertRaises(ValidationError):
                    billable(bought, actual, threshold_seconds=threshold)

    def test_only_selected_seat_is_repriced_at_original_commission(self):
        from orders.early_completion_hours import HourlySeatAmounts, hourly_seat_amounts
        from orders.settlement import SettlementError

        original = {1: (1_000, 7), 2: (1_000, 20)}
        purchased = 3600
        actual = 35 * 60
        billable = reservation_pricing.early_completion_seconds(purchased, actual)
        updated_first = hourly_seat_amounts(original[1][0], purchased_seconds=purchased,
                                          billable_seconds=billable, commission_rate=original[1][1])
        unchanged_second = hourly_seat_amounts(original[2][0], purchased_seconds=purchased,
                                              billable_seconds=purchased, commission_rate=original[2][1])
        self.assertEqual(updated_first, HourlySeatAmounts(500, 465, 35))
        self.assertEqual(unchanged_second, HourlySeatAmounts(0, 800, 200))
        self.assertEqual(sum(sum((row.refund_amount, row.provider_income, row.shop_income))
                             for row in (updated_first, unchanged_second)), 2_000)
        with self.assertRaises(SettlementError):
            hourly_seat_amounts(1_000, purchased_seconds=purchased, billable_seconds=1_801, commission_rate=7)
