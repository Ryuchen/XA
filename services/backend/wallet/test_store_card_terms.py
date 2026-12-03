from unittest import TestCase

from wallet.store_card_terms import StoreCardOpeningTerms, renewed_store_card_principal


class StoreCardTermsTest(TestCase):
    def renew(self, **overrides):
        terms = dict(card_tier_id=7, current_tier_id=7, principal_hundredths=20_000,
                     paid_fen=1_000, minimum_fen=1_000, ceiling_fen=3_000)
        return renewed_store_card_principal(**(terms | overrides))

    def test_exact_current_minimum_and_ceiling_are_allowed(self):
        self.assertEqual(self.renew(), 30_000)

    def test_current_terms_govern_existing_card(self):
        with self.assertRaisesRegex(ValueError, '最低续充'):
            self.renew(minimum_fen=1_001, ceiling_fen=4_000)
        with self.assertRaisesRegex(ValueError, '本金上限'):
            self.renew(ceiling_fen=2_999)
        self.assertEqual(self.renew(paid_fen=1_001, minimum_fen=1_001, ceiling_fen=4_000), 30_010)

    def test_fractional_principal_is_not_floored_at_limit(self):
        with self.assertRaisesRegex(ValueError, '本金上限'):
            self.renew(principal_hundredths=20_001)

    def test_rejects_cross_tier_and_noninteger_money(self):
        with self.assertRaisesRegex(ValueError, '原卡档'):
            self.renew(current_tier_id=8)
        for override in ({'paid_fen': True}, {'paid_fen': 1_000.0}, {'principal_hundredths': -1},
                         {'minimum_fen': 3_001}, {'ceiling_fen': 10**20}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.renew(**override)

    def test_opening_terms_do_not_follow_current_tier_changes(self):
        scope = {32}
        opened = StoreCardOpeningTerms('sample', 7, 1, 97, scope)
        scope.clear()
        scope.add(33)
        updated = StoreCardOpeningTerms('sample', 7, 2, 95, scope)
        self.assertEqual(opened.rate_for_service(store_slug='sample', service_id=32, is_companion_service=True), 97)
        self.assertIsNone(opened.rate_for_service(store_slug='sample', service_id=33, is_companion_service=True))
        self.assertEqual(updated.rate_for_service(store_slug='sample', service_id=33, is_companion_service=True), 95)
        self.assertEqual((opened.tier_version, updated.tier_version), (1, 2))

    def test_opening_terms_deny_other_store_and_nonservice_with_same_numeric_id(self):
        opened = StoreCardOpeningTerms('sample', 7, 1, 97, {1})
        self.assertIsNone(opened.rate_for_service(store_slug='other', service_id=1, is_companion_service=True))
        self.assertIsNone(opened.rate_for_service(store_slug='sample', service_id=1, is_companion_service=False))
        self.assertIsNone(opened.rate_for_service(store_slug='sample', service_id=True, is_companion_service=True))
        self.assertIsNone(opened.rate_for_service(store_slug='sample', service_id=1, is_companion_service=1))

    def test_rejects_invalid_opening_terms(self):
        fields = dict(store_slug='sample', tier_id=7, tier_version=1, price_rate=97, eligible_service_ids={1})
        for override in ({'store_slug': ''}, {'tier_version': 0}, {'price_rate': 101}, {'eligible_service_ids': {True}}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                StoreCardOpeningTerms(**(fields | override))
