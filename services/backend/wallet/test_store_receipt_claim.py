from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone

from common.mysql_test_support import require_disposable_mysql
from stores.context import store_context
from stores.db import transaction
from stores.models import Store
from wallet.models import StoreReceiptClaim
from wallet.store_card_receipts import claim_store_receipt


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys(),
            'requires two isolated store databases')
class StoreReceiptClaimTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def test_receipt_collision_serializes_across_funding_purposes_only_in_current_store(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        stores = [
            Store.objects.update_or_create(slug=slug, defaults={
                'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE,
                'initialized_at': timezone.now(),
            })[0]
            for slug, alias in (('shenglang', 'store_a'), ('xinan', 'store_b'))
        ]
        gate = Barrier(2, timeout=10)
        reference = 'same-isolated-card-receipt'

        def claim(purpose):
            try:
                with store_context(stores[0]), transaction.atomic():
                    gate.wait()
                    try:
                        return purpose, claim_store_receipt(reference if purpose == 'WALLET' else reference.upper(),
                                                            purpose=purpose)
                    except ValueError as exc:
                        return purpose, str(exc)
            finally:
                connections['store_a'].close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = dict(pool.map(claim, ('WALLET', 'CARD')))
        winners = [purpose for purpose, result in outcomes.items() if result is True]
        self.assertEqual(len(winners), 1, outcomes)
        winner = winners[0]
        self.assertEqual(outcomes['CARD' if winner == 'WALLET' else 'WALLET'], '该收款流水已登记为其他用途')
        with store_context(stores[0]):
            with self.assertRaisesRegex(ValueError, '门店事务'):
                claim_store_receipt(reference, purpose=winner)
            self.assertEqual(list(StoreReceiptClaim.objects.values_list('purpose', flat=True)), [winner])
            with transaction.atomic():
                self.assertFalse(claim_store_receipt(reference, purpose=winner))
        with store_context(stores[1]), transaction.atomic():
            self.assertTrue(claim_store_receipt(reference, purpose='CARD'))
