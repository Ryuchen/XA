from datetime import timedelta

from django.db import connection
from django.test import override_settings

from orders.models import Order
from orders.tests.factories import make_completed_order
from wallet.models import IncomeHold, RefundDepositIncomeApplication, Transaction, get_platform_wallet
from wallet import test_gift_income_clocks
from wallet.test_gift_income_clocks import release_due_income
from wallet import test_refund_deposit_deficit


@override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
class RefundDepositGiftTest(test_gift_income_clocks.GiftIncomeClocksTest):
    def setUp(self):
        super().setUp()
        self.account = self.accounts[1]
        self.profile = self.provider.escort_profile
        self.profile.deposit_mode = 'EARNINGS'
        self.profile.deposit_paid = 10000
        self.profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.wallet = self.provider_wallet
        self.platform = get_platform_wallet()
        self.platform.balance = 10000
        self.platform.save(update_fields=['balance'])
        self.order = make_completed_order(self.boss, self.provider, amount=10000,
            provider_account=self.account, payment_status='PAID')

    def test_zero_clock_gift_replenishes_deficit_in_real_send_flow(self):
        deficit = test_refund_deposit_deficit.RefundDepositDeficitTest.deficit(self, 200)
        self.configure(0, 0)
        gift = self.send('gift-refund-deficit-zero')
        deficit.refresh_from_db(); self.provider_wallet.refresh_from_db(); self.profile.refresh_from_db()
        self.assertEqual((deficit.remaining, self.provider_wallet.balance, self.profile.deposit_paid), (0, 1400, 10000))
        source = gift.transactions.get(tx_type='GIFT', wallet=self.provider_wallet)
        self.assertEqual(RefundDepositIncomeApplication.objects.get(source_transaction=source).applied_amount, 200)

    def _send_hundredth_gift(self, request_id):
        self._precise_gift_wallets()
        self.gift.price, self.gift.commission_rate = 2007, 7
        self.gift.save(update_fields=['price', 'commission_rate'])
        path = '/api/orders/gifts/send/'
        payload = {
            'gift_service_id': self.gift.pk, 'provider_id': self.account.pk, 'quantity': 1,
            'expected_amount': 20070, 'coin_units_per_coin': 100, 'client_request_id': request_id,
        }
        result = self.clients[0].post(path, payload, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        replay = self.clients[0].post(path, payload, format='json').data
        self.assertEqual(replay['fundResult']['data'], result.data['data'])
        return Order.objects.get(pk=result.data['data']['id'])

    def test_zero_clock_hundredth_gift_records_that_no_repayment_was_due(self):
        self.configure(0, 0)
        gift = self._send_hundredth_gift('hundredth-gift-no-gap')
        source = gift.transactions.get(tx_type='GIFT', wallet=self.provider_wallet)
        self.provider_wallet.refresh_from_db()
        application = RefundDepositIncomeApplication.objects.get(source_transaction=source)
        self.assertEqual((source.amount, source.coin_units_per_coin, self.provider_wallet.balance,
                          application.available_amount, application.applied_amount), (18666, 100, 18666, 18666, 0))
        self.assertFalse(application.repayments.exists())
        self.assertFalse(IncomeHold.objects.filter(income_transaction=source).exists())

    def test_due_hundredth_gift_releases_while_no_repayment_is_due(self):
        self.configure(0, 1)
        gift = self._send_hundredth_gift('hundredth-gift-due-no-gap')
        hold = IncomeHold.objects.get(income_transaction__order=gift)
        self._release_due_hold_once(hold)
        application = RefundDepositIncomeApplication.objects.get(source_transaction=hold.release_transaction)
        self.assertEqual((hold.release_transaction.amount, hold.release_transaction.coin_units_per_coin,
                          self.provider_wallet.balance, self.provider_wallet.frozen_amount,
                          application.available_amount, application.applied_amount), (18666, 100, 18666, 0, 18666, 0))
        self.assertFalse(application.repayments.exists())

    def test_old_gift_hold_releases_in_current_wallet_unit_when_no_repayment_is_due(self):
        from django.db.models import F
        from wallet.models import Wallet

        self.configure(0, 1)
        gift = self.send('legacy-gift-release-after-upgrade')
        hold = IncomeHold.objects.get(income_transaction__order=gift)
        Wallet.objects.filter(pk=self.provider_wallet.pk).update(coin_units_per_coin=100,
            balance=F('balance') * 10, frozen_amount=F('frozen_amount') * 10)
        self._release_due_hold_once(hold)
        source, release = hold.income_transaction, hold.release_transaction
        application = RefundDepositIncomeApplication.objects.get(source_transaction=release)
        self.assertEqual((source.amount, source.coin_units_per_coin, hold.amount, release.amount,
                          release.coin_units_per_coin, self.provider_wallet.balance,
                          application.available_amount, application.applied_amount),
                         (1600, 10, 1600, 16000, 100, 16000, 16000, 0))

    def test_hundredth_wallet_with_a_gap_does_not_delay_another_due_gift(self):
        from django.db.models import F
        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.tests.factories import make_provider
        from wallet.models import Wallet
        from wallet.services import get_wallet

        self.configure(0, 1)
        first = self.send('gift-before-wallet-upgrade-with-gap')
        deficit = test_refund_deposit_deficit.RefundDepositDeficitTest.deficit(self, 200)
        other = make_provider(display_name='另一位收礼陪玩')
        account = get_or_create_account_for_legacy_user(other)
        other.escort_profile.account = account
        other.escort_profile.save(update_fields=['account'])
        other_wallet = get_wallet(user=other, account=account)
        sent = self.clients[0].post('/api/orders/gifts/send/', {
            'gift_service_id': self.gift.pk, 'provider_id': account.pk, 'quantity': 1,
            'expected_amount': 2000, 'client_request_id': 'gift-before-wallet-upgrade-without-gap',
        }, format='json')
        self.assertEqual(sent.data['code'], 0, sent.data)
        other_hold = IncomeHold.objects.get(income_transaction__order_id=sent.data['data']['id'])
        blocked = IncomeHold.objects.get(income_transaction__order=first)
        Wallet.objects.filter(pk__in=(self.provider_wallet.pk, other_wallet.pk)).update(coin_units_per_coin=100,
            balance=F('balance') * 10, frozen_amount=F('frozen_amount') * 10)
        self._release_due_hold_once(other_hold, limit=1)
        blocked.refresh_from_db()
        deficit.refresh_from_db()
        other_wallet.refresh_from_db()
        self.assertEqual((blocked.released_at, deficit.remaining, self.provider_wallet.frozen_amount), (None, 200, 16000))
        self.assertEqual((other_hold.release_transaction.amount, other_wallet.balance, other_wallet.frozen_amount),
                         (16000, 16000, 0))

    def _release_due_hold_once(self, hold, *, limit=500):
        at = hold.release_at + timedelta(seconds=1)
        if connection.vendor == 'mysql':
            from common.mysql_test_support import mysql_settlement_time
            from wallet.income import release_due_income as release
            with mysql_settlement_time(at):
                self.assertEqual(release(limit=limit), 1)
                self.assertEqual(release(limit=limit), 0)
        else:
            self.assertEqual(release_due_income(now=at, limit=limit), 1)
            self.assertEqual(release_due_income(now=at, limit=limit), 0)
        hold.refresh_from_db()
        self.provider_wallet.refresh_from_db()

    def test_gift_replenishes_only_after_both_clocks(self):
        deficit = test_refund_deposit_deficit.RefundDepositDeficitTest.deficit(self, 200)
        self.configure(1, 2)
        gift = self.send('gift-refund-deficit-delayed')
        self.assertEqual(release_due_income(now=gift.completed_at + timedelta(hours=1)), 0)
        deficit.refresh_from_db(); self.assertEqual(deficit.remaining, 200)
        self.assertEqual(release_due_income(now=gift.completed_at + timedelta(hours=2)), 1)
        deficit.refresh_from_db(); self.provider_wallet.refresh_from_db(); self.profile.refresh_from_db()
        self.assertEqual((deficit.remaining, self.provider_wallet.balance, self.profile.deposit_paid), (0, 1400, 10000))

    def test_legacy_hold_waiting_for_reconciliation_does_not_starve_due_gift(self):
        from django.utils import timezone
        deficit = test_refund_deposit_deficit.RefundDepositDeficitTest.deficit(self, 200)
        source = Transaction.objects.create(wallet=self.provider_wallet, order=self.order,
            tx_type='INCOME', amount=100, balance_before=0, balance_after=100, remark='订单收入：历史')
        self.provider_wallet.frozen_amount = 100
        self.provider_wallet.save(update_fields=['frozen_amount'])
        old = IncomeHold.objects.create(wallet=self.provider_wallet, income_transaction=source,
            amount=100, deposit_amount=50, release_at=timezone.now()-timedelta(hours=1))
        self.configure(1, 1)
        gift = self.send('gift-behind-unreconciled-hold')
        self.assertEqual(release_due_income(now=gift.completed_at+timedelta(hours=2), limit=1), 1)
        old.refresh_from_db(); deficit.refresh_from_db()
        self.assertIsNone(old.released_at)
        self.assertEqual(deficit.remaining, 0)

    @override_settings(REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_gift_full_repayment_closes_open_recovery_permit(self):
        from stores.db import transaction
        from orders.services import ensure_provider_dispatch_locks, lock_provider_dispatch
        from orders.tests.factories import make_order
        from wallet.refund_recovery_order import reserve
        deficit = test_refund_deposit_deficit.RefundDepositDeficitTest.deficit(self, 200)
        recovery = make_order(self.boss, provider=self.provider, provider_account=self.account,
                              status='GRABBED', payment_status='PAID')
        ensure_provider_dispatch_locks([self.account.pk])
        with transaction.atomic():
            lock_provider_dispatch([self.account.pk])
            permit = reserve(self.profile, recovery)
        self.configure(0, 0)
        gift = self.send('gift-closes-refund-permit')
        permit.refresh_from_db(); deficit.refresh_from_db()
        self.assertEqual((permit.close_reason, deficit.remaining), ('GAP_PAID', 0))
        self.assertEqual(permit.income_application.source_transaction.order_id, gift.pk)
