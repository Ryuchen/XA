from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from common.mysql_test_support import require_disposable_mysql
from engagement.confirmation import process_order
from orders.models import (GameCategory, Order, OrderAddonFundingReleaseRun, OrderAddonHandover,
    OrderAddonPayment, OrderAddonSettlement, OrderProvider, ServiceAddonConfiguration, ServiceAddonPriceOption)
from orders.points_funding_evidence import verify_order_funding
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_escort_level, make_provider, make_service, make_user
from stores.context import store_context
from stores.models import StoreDomain
from wallet.models import ProviderReport, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys()
            and connections['store_a'].vendor == 'mysql', 'Requires isolated control and two MySQL stores')
class OrdinaryAddonReturnCutoverMySQLTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def test_returned_and_untouched_addons_settle_once_after_cutover(self):
        from orders.tests.test_ordinary_addon_production_refund import OrdinaryAddonProductionRefundMySQLRaceTest
        from orders.tests.test_ordinary_refund_without_addon_funding import OrdinaryRefundWithoutAddonFundingTest
        from stores.test_platform_pass_repayment import PlatformPassRepaymentTests
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        scenario = {**OrdinaryRefundWithoutAddonFundingTest._overridden_settings,
            'ORDINARY_SERVICE_FUNDING_ENABLED': True, 'ORDINARY_FOLLOWUP_MYSQL_ENABLED': True,
            'NEGOTIATION_FOLLOWUP_ENABLED': True, 'RECEIPT_USAGE_LEDGER_ENABLED': True,
            'SERVICE_POINTS_CHECKOUT_TESTING': False, 'SERVICE_ORDINARY_FUNDING_TESTING': False,
            'SERVICE_POINTS_FUNDING_TESTING': False, 'ADDON_PAYMENT_INTERNAL_TESTING': False,
            'ADDON_ORDER_FUNDING_INTERNAL_TESTING': False, 'ADDON_SETTLEMENT_INTERNAL_TESTING': False,
            'ADDON_REFUND_EXECUTION_INTERNAL_TESTING': False, 'ADDON_HANDOVER_INTERNAL_TESTING': False,
            'ADDON_COMPLETION_INTERNAL_TESTING': False, 'ORDINARY_REFUNDED_ADDON_FUNDING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_NO_ADDON_FUNDING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_SETTLEMENT_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_PERSON_POSTING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_FINALIZE_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_RELEASE_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_COMPLETION_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_HANDOVER_FUNDING_INTERNAL_TESTING': False,
            'STORE_DOMAIN_INDEX_DIR': self.enterContext(TemporaryDirectory()),
            'ALLOWED_HOSTS': ['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
            'WALLET_HUNDREDTHS_API_ENABLED': True, 'WALLET_BOOK_WRITE_GATE_ENABLED': False}
        self.enterContext(override_settings(**scenario))
        stores = WalletPrecisionAuditTests.make_stores(self)
        for store, host in zip(stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        finance = PlatformPassRepaymentTests(methodName='test_scoped_registration_and_cross_store_duplicate')
        with patch('stores.test_platform_pass_repayment.xinan_store', return_value=stores[1]):
            finance.setUp()
        self.addCleanup(finance.doCleanups)
        with store_context(stores[0]):
            fixture = OrdinaryAddonProductionRefundMySQLRaceTest(
                methodName='test_concurrent_single_addon_completion_confirmation')
            fixture.client = APIClient(HTTP_HOST='sl.esports.club')
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            self._exercise(fixture, finance)

    def _exercise(self, fixture, finance):
        client, login = fixture.client, fixture.login

        def post(path, body, *, actor=None):
            if actor is not None:
                login(actor)
            return fixture.ok(client.post(path, body, format='json'))

        def reject_writes(execute, sql, params, many, context):
            self.assertNotIn(sql.lstrip().split(maxsplit=1)[0].upper(), ('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
            return execute(sql, params, many, context)

        boss = fixture.accounts[fixture.boss.pk]
        terminated = fixture.accounts[fixture.provider.pk]
        original_user = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        original = get_or_create_account_for_legacy_user(original_user)
        fixture.accounts[original_user.pk] = original
        profile = original_user.escort_profile
        profile.account, profile.deposit_business_cycle = original, original.business_cycle
        profile.level = make_escort_level(commission_rate=40)
        profile.save(update_fields=['account', 'deposit_business_cycle', 'level'])
        boss.inviter = get_or_create_account_for_legacy_user(make_user())
        boss.inviter_commission_rate = 30
        boss.save(update_fields=['inviter', 'inviter_commission_rate'])
        membership_role = fixture.admin.admin_membership.roles.first()
        membership_role.permissions = [*membership_role.permissions, 'support:edit']
        membership_role.save(update_fields=['permissions'])
        game = GameCategory.objects.create(name='隔离组合加购')
        fixture.service.game_category = game
        fixture.service.billing_provider_count = fixture.service.fulfillment_provider_count = 2
        fixture.service.commission_policy = 'FUN'
        fixture.service.save(update_fields=['game_category', 'billing_provider_count', 'fulfillment_provider_count', 'commission_policy'])
        for user in (fixture.provider, original_user):
            user.escort_profile.service_items.add(fixture.service)
        addon = make_service(name='两笔原付款', game_category=game, is_addon=True)
        config = ServiceAddonConfiguration.objects.create(service=fixture.service, addon=addon, enabled=True,
            condition_mode='NONE', conditions='', version=1)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1000)
        fixture.ok(fixture.recharge())
        fixture.ok(fixture.recharge(trade_no='goal27-receipt-second', request_id='goal27-recharge-second'))
        order_id = post('/api/orders/create/', {'service_id': fixture.service.pk,
            'provider_ids': [terminated.pk, original.pk], 'gift_balance_amount': 1000,
            'support_contact_id': fixture.card.pk, 'client_request_id': 'goal27-main'}, actor=fixture.boss)['id']
        order_url = f'/api/orders/orders/{order_id}/'
        for user in (fixture.provider, original_user):
            login(user)
            fixture.ok(client.post(order_url + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))

        login(fixture.boss)
        intents = order_url + 'addons/intents/'
        payment_ids = []
        for request_id in ('goal27-addon-return', 'goal27-addon-retained'):
            intent = post(intents, {'addon_id': addon.pk, 'unit': 'HOUR', 'quantity': 1,
                'configuration_version': 1, 'provider_account_id': original.pk, 'request_id': request_id,
                'expected_amount': 1000, 'gift_balance_amount': 0, 'compensation_balance_amount': 0})
            payment_ids.append(post(f"{intents}{intent['id']}/pay/", {})['payment_id'])
        paid = OrderAddonPayment.objects.filter(intent__order_id=order_id).order_by('pk')
        first_payment, sibling = (paid.get(pk=payment_id) for payment_id in payment_ids)
        original_segment = first_payment.intent.segment_id
        debit_rows = paid.values_list('pk', 'intent__request_id', 'intent__provider_id', 'intent__segment_id',
                                      'buyer_transaction_id', 'buyer_transaction__amount',
                                      'buyer_transaction__coin_units_per_coin')
        self.assertNotEqual(first_payment.buyer_transaction_id, sibling.buyer_transaction_id)
        debits = [(first_payment.pk, 'goal27-addon-return', original.pk, original_segment,
                   first_payment.buyer_transaction_id, -1000, 10),
                  (sibling.pk, 'goal27-addon-retained', original.pk, original_segment,
                   sibling.buyer_transaction_id, -1000, 10)]
        self.assertEqual(list(debit_rows.all()), debits)

        claim = fixture.ok(finance.post('shenglang', {**finance.data, 'request_id': str(uuid4()), 'amount': 1000}))['claim_id']
        fixture.ok(finance.action(claim, 'verify', {'request_id': str(uuid4())}, slug='shenglang'))
        allocation_url = f'/api/admin/platform/pass-refund-repayments/shenglang/{claim}/points-allocation'

        def fund_remaining_gap():
            remaining = verify_order_funding(order_id).remaining
            if remaining:
                fixture.ok(finance.client.post(allocation_url, {'request_id': str(uuid4()),
                    'order_id': order_id, 'amount': remaining}, format='json', HTTP_AUTHORIZATION='Bearer ' + finance.token))
            self.assertTrue(verify_order_funding(order_id).fully_funded)

        fund_remaining_gap()
        staff_tickets = f'/api/admin/orders/{order_id}/addons/payments/{first_payment.pk}/handovers/'
        user_tickets = order_url + f'addons/payments/{first_payment.pk}/handovers/'
        first = post(staff_tickets, {'request_id': 'original-addon-handover',
            'target_provider_account_id': terminated.pk, 'retained_basis_raw': 100,
            'completed_work': '原陪玩已完成部分', 'remaining_work': '另一席继续'}, actor=fixture.admin)
        first_vote = f"{user_tickets}{first['id']}/decision/"
        for user in (fixture.boss, original_user, fixture.provider):
            first_receipt = post(first_vote, {'accepted': True}, actor=user)
        self.assertEqual((first_receipt['id'], first_receipt['payment_id'], first_receipt['status'],
                          first_receipt['coin_units_per_coin']), (first['id'], first_payment.pk, 'ACCEPTED', 10))
        fund_remaining_gap()
        case = post('/api/admin/aftersales/open-negotiation/', {'order_id': order_id,
            'affected_provider_account_ids': [terminated.pk], 'reason': '仅终止另一席主单',
            'client_request_id': 'no-addon-case'}, actor=fixture.admin)
        case_path = f"/api/admin/aftersales/{case['id']}/"
        income = OrderProvider.objects.get(order_id=order_id, provider_account=terminated).provider_income
        terms = post(case_path + 'negotiation-proposal/', {'request_id': 'no-addon-proposal', 'expected_version': 0,
            'refund_units': 1000, 'provider_terms': [{'account_id': terminated.pk, 'retained_units': income - 1000}],
            'explanation': '按原主单实退并保留两笔加购'}, actor=fixture.admin)
        for user in (fixture.boss, fixture.provider):
            post(order_url + 'negotiation-proposal/', {'proposal_id': terms['id'], 'accepted': True}, actor=user)
        post(case_path + 'negotiation-execution/', {'proposal_id': terms['id'], 'client_request_id': 'no-addon-execute'},
             actor=fixture.admin)
        order = Order.objects.get(pk=order_id)
        self.assertEqual(order.refund_records.get().amount, 1000)
        self.assertFalse(order.addon_refunds.exists())

        returned = post(staff_tickets, {'request_id': 'zero-handover', 'target_provider_account_id': original.pk,
            'retained_basis_raw': 400, 'completed_work': '终止席已完成部分', 'remaining_work': '原陪玩继续完成'},
            actor=fixture.admin)
        last_ticket = OrderAddonHandover.objects.get(pk=returned['id'])
        self.assertEqual((last_ticket.previous_id, last_ticket.payment_id, last_ticket.target_segment_id),
                         (first['id'], first_payment.pk, original_segment))
        last_vote = f'{user_tickets}{last_ticket.pk}/decision/'
        for user in (fixture.boss, fixture.provider):
            post(last_vote, {'accepted': True}, actor=user)

        # A legacy provider wallet can still be linked only to its Django user.
        wallet_ids = []
        for user, account in ((fixture.provider, terminated), (original_user, original)):
            wallet = get_wallet(user=user, account=account, create=False, bind_missing=False)
            self.assertIsNotNone(wallet)
            self.assertEqual(wallet.coin_units_per_coin, 10)
            wallet_ids.append(wallet.pk)
        WalletBookWriteGate.objects.get_or_create(pk=1)
        store_connection = connections[order._state.db]
        pause = 'goal27-addon-return-cutover'
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True):
            self.assertTrue(pause_wallet_writes(pause))
            login(original_user)
            denied = client.post(last_vote, {'accepted': True}, format='json')
            self.assertEqual((denied.status_code, denied.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), denied.data)
            last_ticket.refresh_from_db()
            self.assertEqual((last_ticket.status, last_ticket.accepted_at), ('PENDING', None))
            self.assertFalse(OrderAddonFundingReleaseRun.objects.filter(handover=last_ticket).exists())
            with store_connection.execute_wrapper(reject_writes):
                self.assertEqual(post(first_vote, {'accepted': True}), first_receipt)
            self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
            with store_connection.execute_wrapper(reject_writes):
                self.assertEqual(post(first_vote, {'accepted': True}), first_receipt)
            self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
            last_receipt = post(last_vote, {'accepted': True}, actor=original_user)
            self.assertEqual((last_receipt['id'], last_receipt['status'], last_receipt['coin_units_per_coin']),
                             (last_ticket.pk, 'ACCEPTED', 10))

            fixture.ok(client.post(order_url + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))
            submitted_at = []
            for user, account in ((fixture.provider, terminated), (original_user, original)):
                report = ProviderReport.objects.get(order_id=order_id, provider_account=account)
                report_url = f'/api/wallet/reports/{report.pk}/'
                login(user)
                kinds = ('COMPLETION', 'RESULT') if account.pk == terminated.pk else ('RESULT',)
                for kind in kinds:
                    fixture.ok(client.post(report_url + 'images/', {'kind': kind, 'image': flow.screenshot()}, format='multipart'))
                post(report_url + 'submit/', {})
                post(f'/api/admin/reports/{report.pk}/approve/', {}, actor=fixture.admin)
                report.refresh_from_db()
                submitted_at.append(report.submitted_at)

            wallets = Wallet.objects.filter(pk__in=wallet_ids).order_by('pk')
            self.assertEqual(list(wallets.values_list('coin_units_per_coin', flat=True)), [100, 100])
            balances = wallets.values_list('pk', 'balance', 'frozen_amount', 'coin_units_per_coin')
            credits = OrderAddonSettlement.objects.filter(payment__in=paid).order_by('pk').values_list(
                'pk', 'payment_id', 'segment_id', 'income_transaction__wallet__account_id', 'amount',
                'income_transaction_id', 'income_transaction__amount', 'income_transaction__coin_units_per_coin')
            self.assertFalse(credits.exists())
            ledger = order.transactions.order_by('pk').values_list('pk', 'wallet_id', 'tx_type', 'amount', 'coin_units_per_coin')
            with flow.settlement_time(max(submitted_at) + timedelta(hours=77)):
                self.assertTrue(process_order(order_id))
                posted = list(credits.all())
                entries = list(ledger.all())
                paid_balances = list(balances.all())
                order.refresh_from_db()
                settled_at = order.settled_at
                process_order(order_id)
            order.refresh_from_db()
            self.assertIsNotNone(settled_at)
            self.assertEqual(order.settled_at, settled_at)
            self.assertEqual(order.points_settlement.ordinary_refund_addon_evidence.wallet_cutover_id, pause)
            self.assertCountEqual([(payment_id, segment, account, amount, raw, unit)
                                  for _, payment_id, segment, account, amount, _, raw, unit in posted], [
                (first_payment.pk, last_ticket.source_segment_id, terminated.pk, 320, 3200, 100),
                (first_payment.pk, original_segment, original.pk, 360, 3600, 100),
                (sibling.pk, original_segment, original.pk, 600, 6000, 100),
            ])
            addon_remark = f'订单收入：{order.order_no} 加购 '
            self.assertCountEqual(order.transactions.filter(tx_type='INCOME', remark__startswith=addon_remark)
                                  .values_list('pk', 'remark'),
                                  [(tx_id, f'{addon_remark}{payment_id}') for _, payment_id, _, _, _, tx_id, *_ in posted])
            self.assertEqual(list(credits.all()), posted)
            self.assertEqual(list(ledger.all()), entries)
            self.assertEqual(list(balances.all()), paid_balances)
            self.assertEqual(list(debit_rows.all()), debits)
