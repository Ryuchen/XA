"""Read-side regression for frozen principal with a depleted source lot."""

from django.test import TransactionTestCase, override_settings

from integrations import test_wechatpay_payment_evidence as payment_fixtures
from wallet.models import ClosureReturnCase, Transaction
from wallet.wechat_recharge_models import WeChatRechargeReceipt
from wallet.wechat_recharge_posting import verified_refund_observation
from wallet.wechat_recharge_views import _query_original

from . import test_platform_closure_returns as closure_fixtures
from .context import store_context


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang',
        'xa.esports.club': 'xinan',
        'testserver': 'shenglang',
    },
)
class FrozenWeChatSourceRecheckTest(TransactionTestCase):
    _fixtures = closure_fixtures.PlatformClosureReturnTests
    databases = _fixtures.databases
    setUp = _fixtures.setUp
    actor = _fixtures.actor
    platform_client = _fixtures.platform_client
    boss = _fixtures.boss
    points = _fixtures.points
    verified_recharge = _fixtures.verified_recharge
    wechat_recharge = _fixtures.wechat_recharge
    url = _fixtures.url
    enter_settlement = _fixtures.enter_settlement
    prepare = _fixtures.prepare
    listed = _fixtures.listed

    def _detail(self, store, case_id):
        response = self.finance_client.get(self.url(store, f'/{case_id}'))
        self.assertEqual(response.status_code, 200, response.content)
        return response.data['data']

    def _assert_frozen(self, store, case_id, principal):
        with store_context(store):
            case = ClosureReturnCase.objects.select_related('wallet').get(pk=case_id)
            source = case.lots.select_related('source_lot').get()
            self.assertEqual((case.status, case.wallet.balance, case.wallet.frozen_amount),
                             ('FROZEN', 0, principal))
            self.assertEqual((source.source_lot.remaining, source.principal_units), (0, principal))
            self.assertEqual(list(case.events.values_list('kind', flat=True)), ['PREPARED'])
            self.assertEqual(list(Transaction.objects.filter(wallet_id=case.wallet_id, tx_type__startswith='CLOSURE_')
                                  .values_list('tx_type', 'amount')), [('CLOSURE_FREEZE', -principal)])

    def test_signed_refund_flags_zero_remaining_frozen_source_only_in_its_store(self):
        amount_fen, principal = 123, 1230
        self.assertNotEqual(self.first.database_alias, self.second.database_alias)
        cases = {}
        for store in (self.first, self.second):
            account, record = self.wechat_recharge(store, amount_fen=amount_fen, gift=0)
            self.enter_settlement(store)
            prepared = self.prepare(
                store, account, coin_units_per_coin=100,
                expected_wallet_units=principal, expected_principal_units=principal,
            )
            self.assertEqual(prepared.status_code, 201, prepared.content)
            case_id = prepared.data['data']['case_id']
            self._assert_frozen(store, case_id, principal)
            cases[store.slug] = account, record, case_id

        neighbor, neighbor_record, neighbor_case = cases[self.first.slug]
        account, record, case_id = cases[self.second.slug]
        self.assertEqual((neighbor.pk, neighbor_record.trade_no), (account.pk, record.trade_no))

        neighbor_before, neighbor_row = self.listed(self.first, neighbor.pk)
        neighbor_detail_before = self._detail(self.first, neighbor_case)
        self.assertEqual((neighbor_row['status'], neighbor_row['refund_fen']), ('FROZEN', amount_fen))
        before, row = self.listed(self.second, account.pk)
        self.assertEqual((row['status'], row['refund_fen']), ('FROZEN', amount_fen))
        self.assertTrue(before.data['data']['summary']['complete'])

        payment_fixtures.PaymentEvidenceTest.setUpClass()
        channel = payment_fixtures.PaymentEvidenceTest()
        channel.setUp()
        with store_context(self.second):
            receipt = record.wechat_receipt
            intent = receipt.intent
            channel.set_response({
                **channel.payload(), 'trade_state': 'REFUND', 'out_trade_no': intent.merchant_order_no,
                'transaction_id': receipt.transaction_id, 'success_time': receipt.paid_at.isoformat(),
                'amount': {'total': amount_fen, 'payer_total': amount_fen,
                           'currency': 'CNY', 'payer_currency': 'CNY'},
                'promotion_detail': [],
            })
            self.assertEqual(_query_original(intent, channel.gateway), 'REFUND')
            intent.refresh_from_db()
            self.assertIsNotNone(verified_refund_observation(intent))

        after, row = self.listed(self.second, account.pk)
        detail = self._detail(self.second, case_id)
        neighbor_after, _ = self.listed(self.first, neighbor.pk)
        self.assertEqual(neighbor_after.data['data'], neighbor_before.data['data'])
        self.assertEqual(self._detail(self.first, neighbor_case), neighbor_detail_before)
        with store_context(self.first):
            receipt = WeChatRechargeReceipt.objects.select_related('intent').get(recharge=neighbor_record)
            self.assertIsNone(verified_refund_observation(receipt.intent))
        self._assert_frozen(self.first, neighbor_case, principal)
        self._assert_frozen(self.second, case_id, principal)

        for name, result in (('list', row), ('detail', detail)):
            with self.subTest(view=name):
                self.assertEqual(result['status'], 'REVIEW_REQUIRED', result)
                self.assertIsNone(result['principal_units'])
                self.assertIsNone(result['refund_fen'])
                self.assertEqual(result['frozen_units'], principal)
                self.assertTrue(result['blocking_reasons'], result)
        summary = after.data['data']['summary']
        with self.subTest(view='summary'):
            self.assertFalse(summary['complete'], summary)
            self.assertIsNone(summary['totals'])
