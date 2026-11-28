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
