"""资金口径修复的回归测试。

覆盖三处历史缺陷，每条用例都对应一个曾经真实存在的账务漏洞：

1. **提现税额账务黑洞**：陪玩钱包按税前全额扣减，但代扣的 ``tax_amount``
   既不入平台钱包也无任何 Transaction，这部分钱在账面上凭空消失；
   同时到账通知用的是税前金额，与陪玩实收对不上。
2. **历史报单回执缺失**：已有订单的报单缺少原提交回执时，审核必须阻断，
   原报单、陪玩余额和流水保持不变。
3. **负数调账语义错位**：后台调减余额落的是 ``WITHDRAW``（提现）流水，
   污染提现口径的统计与对账。
"""

from django.test import override_settings
from rest_framework.test import APITestCase

from uuid import uuid4

from orders.tests.factories import (
    Transaction,
    make_completed_order,
    make_provider,
    make_superuser,
    make_user,
    make_wallet,
)
from wallet.models import (
    WITHDRAW_TAX_RATE_KEY,
    ProviderReport,
    SystemConfig,
    Wallet,
    WithdrawRequest,
    get_platform_wallet,
)


class WithdrawTaxAccountingTest(APITestCase):
    """提现代扣税必须进平台钱包并留痕，且通知口径为实际到账。"""

    def setUp(self):
        self.admin = make_superuser()
        self.provider = make_provider()
        make_wallet(self.provider, balance=50000)

    def _set_tax_rate(self, rate):
        SystemConfig.objects.update_or_create(
            key=WITHDRAW_TAX_RATE_KEY, defaults={'value': str(rate)},
        )

    def _apply(self, amount=20000):
        self.client.force_authenticate(self.provider)
        res = self.client.post('/api/wallet/withdraw/', {
            'amount': amount,
            'payee_method': 'WECHAT',
            'payee_account': 'wx123',
            'payee_name': '李四',
            'client_request_id': uuid4().hex,
        })
        self.assertEqual(res.data['code'], 0)
        return WithdrawRequest.objects.get(user=self.provider)

    def test_apply_snapshots_tax_fields(self):
        self._set_tax_rate(10)
        withdraw = self._apply(amount=20000)
        self.assertEqual(withdraw.tax_rate, 10)
        self.assertEqual(withdraw.tax_amount, 2000)
        self.assertEqual(withdraw.actual_amount, 18000)

    def test_reject_does_not_touch_platform_wallet(self):
        self._set_tax_rate(10)
        withdraw = self._apply(amount=20000)
        platform_before = get_platform_wallet().balance

        self.client.force_authenticate(self.admin)
        claim = self.client.post(f'/api/admin/withdrawals/{withdraw.id}/claim/').data
        self.assertEqual(claim['code'], 0)
        res = self.client.post(
            f'/api/admin/withdrawals/{withdraw.id}/reject/',
            {'audit_remark': '收款信息有误', 'expected_claimed_at': claim['data']['claimed_at']},
        )

        self.assertEqual(res.data['code'], 0)
        self.assertEqual(get_platform_wallet().balance, platform_before)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 50000)


class HistoricalReportReviewTest(APITestCase):
    def test_unverified_report_cannot_be_approved_or_credit_wallet(self):
        provider = make_provider()
        order = make_completed_order(make_user(), provider, amount=10000, provider_income=8000)
        report = ProviderReport.objects.create(provider=provider, order=order, game_name='王者', amount=10000)
        wallet = Wallet.objects.get(user=provider)
        balance_before = wallet.balance
        ledger_before = list(wallet.transactions.order_by('pk').values_list('pk', 'amount', 'status'))
        self.client.force_authenticate(make_superuser())

        response = self.client.post(f'/api/admin/reports/{report.pk}/approve/')

        self.assertEqual((response.status_code, response.data['code']), (409, 409), response.data)
        self.assertEqual(response.data['msg'], '旧报单原提交回执缺失或时间已变化')
        report.refresh_from_db()
        wallet.refresh_from_db()
        self.assertEqual((report.status, report.payout_amount, report.transaction_id),
                         (ProviderReport.Status.PENDING, 0, None))
        self.assertEqual(wallet.balance, balance_before)
        self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', 'amount', 'status')), ledger_before)


class WalletAdjustTxTypeTest(APITestCase):
    """后台调账必须使用独立的 ADJUST 类型，不得借用 REWARD / WITHDRAW。"""

    def setUp(self):
        self.admin = make_superuser()
        self.customer = make_user()
        make_wallet(self.customer, balance=10000)
        self.wallet = Wallet.objects.get(user=self.customer)

    def _adjust(self, amount, remark='测试调账'):
        self.client.force_authenticate(self.admin)
        return self.client.post(
            f'/api/admin/wallets/{self.wallet.id}/adjust/',
            {'amount': amount, 'remark': remark, 'client_request_id': uuid4().hex},
        )

    def test_negative_adjust_is_not_recorded_as_withdraw(self):
        res = self._adjust(-3000)

        self.assertEqual(res.data['code'], 0)
        tx = Transaction.objects.get(wallet=self.wallet)
        self.assertEqual(tx.tx_type, Transaction.TxType.ADJUST)
        self.assertEqual(tx.amount, -3000)
        self.assertFalse(
            Transaction.objects.filter(
                wallet=self.wallet, tx_type=Transaction.TxType.WITHDRAW,
            ).exists()
        )

    def test_positive_adjust_is_not_recorded_as_reward(self):
        res = self._adjust(3000)

        self.assertEqual(res.data['code'], 0)
        tx = Transaction.objects.get(wallet=self.wallet)
        self.assertEqual(tx.tx_type, Transaction.TxType.ADJUST)
        self.assertEqual(tx.amount, 3000)
        self.assertFalse(
            Transaction.objects.filter(
                wallet=self.wallet, tx_type=Transaction.TxType.REWARD,
            ).exists()
        )

    def test_adjust_keeps_balance_and_operator_trace(self):
        self._adjust(-3000, remark='误充回退')

        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 7000)
        tx = Transaction.objects.get(wallet=self.wallet)
        self.assertEqual(tx.balance_before, 10000)
        self.assertEqual(tx.balance_after, 7000)
        self.assertEqual(tx.remark, '误充回退')
        self.assertEqual(tx.operator_id, self.admin.id)
