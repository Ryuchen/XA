from django.test import SimpleTestCase

from wallet.money import legacy_coin_units_to_hundredths, split_coin_hundredths_at_fen


class CashConversionTests(SimpleTestCase):
    def test_cash_is_paid_to_whole_fen_and_reports_the_exact_remainder(self):
        for amount, expected in ((0, (0, 0)), (9, (0, 9)), (10, (1, 0)),
                                 (100_009, (10_000, 9)), (21_474_836_471, (2_147_483_647, 1))):
            with self.subTest(amount=amount):
                self.assertEqual(split_coin_hundredths_at_fen(amount), expected)

    def test_old_units_convert_without_affecting_the_cash_already_owed(self):
        self.assertEqual(legacy_coin_units_to_hundredths(-123), -1_230)
        self.assertEqual(split_coin_hundredths_at_fen(legacy_coin_units_to_hundredths(123)), (123, 0))

    def test_negative_cash_values_and_float_inputs_are_rejected(self):
        for amount in (-1, 100.09, True):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                split_coin_hundredths_at_fen(amount)
