"""Real withdrawal workflow and receipt states used by the provider UI."""
from django.test import override_settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_provider
from stores.models import PlatformAccount, PlatformRoleGrant
from stores.platform_auth import issue_tokens
from wallet.models import IdempotencyKey, SystemConfig, WithdrawalPlatformEvent, WithdrawRequest
from wallet.services import get_wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, PLATFORM_IDENTITY_ENABLED=True,
                   CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'withdraw-workflow-tests'}})
class WithdrawalFeedbackRealTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.provider = make_provider()
        self.admin = make_console_user(['withdraw:view', 'withdraw:audit'])
        self.account = get_or_create_account_for_legacy_user(self.provider)
        admin_account = get_or_create_account_for_legacy_user(self.admin)
        self.admin.admin_membership.account = admin_account
        self.admin.admin_membership.save(update_fields=['account'])
        self.provider.escort_profile.account = self.account
        self.provider.escort_profile.save(update_fields=['account'])
        self.wallet = get_wallet(user=self.provider, account=self.account)
        self.wallet.balance = 60000
        self.wallet.save(update_fields=['balance'])
        SystemConfig.objects.update_or_create(key='withdraw_tax_rate', defaults={'value': '2'})
        self.provider_client = self.client_for(self.account)
        self.staff_client = self.client_for(admin_account)

    @staticmethod
    def client_for(account):
        token, _ = issue_account_tokens(account)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        return client

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data

    def bind(self, account_number, previous=None):
        return self.ok(self.provider_client.put('/api/wallet/withdraw-accounts/WECHAT/', {
            'payee_account': account_number, 'payee_name': '本地测试',
            'expected_id': previous['id'] if previous else 0,
            'expected_version': previous['version'] if previous else 0,
        }, format='json'))['data']

    def payload(self, row, request_id):
        return {'amount': 20000, 'withdrawal_account_id': row['id'],
                'expected_payee_version': row['version'], 'client_request_id': request_id}

    def record_platform_payment(self, request_id, reference, amount_fen):
        finance = PlatformAccount.objects.create(username='feedback-platform-finance', phone='13800001111',
                                                  is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug='shenglang')
        client = APIClient(HTTP_HOST='admin.esports.club')
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_tokens(finance, 'SMS', finance.phone)[0])
        url = f'/api/admin/platform/withdrawals/shenglang/{request_id}/'
        self.ok(client.post(url + 'approve', {'client_request_id': 'feedback-finance-approve'}, format='json'))
        self.ok(client.post(url + 'paid', {
            'client_request_id': 'feedback-finance-paid', 'payout_reference': reference,
            'paid_amount_fen': amount_fen, 'paid_at': timezone.now().isoformat(),
        }, format='json'))

    def test_pending_queue_prioritizes_oldest_request_across_pages(self):
        payee = self.bind('queue-account-1234')
        ids = [self.ok(self.provider_client.post('/api/wallet/withdraw/',
            self.payload(payee, f'oldest-queue-{n}'), format='json'))['data']['request']['id'] for n in range(3)]
        # Same-time requests still have a stable order across pagination.
        first_time = WithdrawRequest.objects.get(pk=ids[0]).created_at
        WithdrawRequest.objects.filter(pk=ids[1]).update(created_at=first_time)
        page1 = self.ok(self.staff_client.get('/api/admin/withdrawals/', {'status':'PENDING', 'page_size':2}))['data']
        page2 = self.ok(self.staff_client.get('/api/admin/withdrawals/', {'status':'PENDING', 'page_size':2, 'page':2}))['data']
        self.assertEqual(page1['pending_order'], 'oldest_first')
        self.assertEqual([row['id'] for row in page1['list'] + page2['list']], ids)
        all_rows = self.ok(self.staff_client.get('/api/admin/withdrawals/'))['data']['list']
        self.assertEqual(all_rows[0]['id'], ids[2])

    def test_provider_sees_claim_release_and_recorded_payout(self):
        payee = self.bind('status-account-1234')
        created = self.ok(self.provider_client.post('/api/wallet/withdraw/',
            self.payload(payee, 'withdraw-processing-progress'), format='json'))['data']['request']
        withdraw_id = created['id']
        self.assertFalse(created['processing'])

        def current():
            rows = self.ok(self.provider_client.get('/api/wallet/withdraw/'))['data']['requests']
            return next(row for row in rows if row['id'] == withdraw_id)

        first = self.ok(self.staff_client.post(f'/api/admin/withdrawals/{withdraw_id}/claim/'))['data']
        self.assertEqual((current()['status'], current()['processing']), ('PENDING', True))
        manager = make_console_user(['withdraw:view', 'withdraw:release'])
        manager_account = get_or_create_account_for_legacy_user(manager)
        manager.admin_membership.account = manager_account
        manager.admin_membership.save(update_fields=['account'])
        self.ok(self.client_for(manager_account).post(f'/api/admin/withdrawals/{withdraw_id}/release-claim/', {
            'confirmed_unpaid': True, 'reason': '隔离验收已核实未打款',
            'expected_claimed_by_account': first['claimed_by_account'], 'expected_claimed_at': first['claimed_at'],
        }, format='json'))
        self.assertEqual((current()['status'], current()['processing']), ('PENDING', False))
        second = self.ok(self.staff_client.post(f'/api/admin/withdrawals/{withdraw_id}/claim/'))['data']
        self.ok(self.staff_client.post(f'/api/admin/withdrawals/{withdraw_id}/approve/', {
            'expected_claimed_at': second['claimed_at'],
        }, format='json'))
        self.assertEqual((current()['status'], current()['payout_reference']), ('STORE_APPROVED', ''))
        self.record_platform_payment(withdraw_id, 'ISOLATED-PAYOUT', created['actual_amount'])
        paid = current()
        self.assertEqual((paid['status'], paid['processing'], paid['payout_reference']),
                         ('PAID', False, 'ISOLATED-PAYOUT'))

    def test_pending_approval_and_changed_account_keep_real_snapshot(self):
        original = self.bind('first-account-1234')
        first_payload = self.payload(original, 'withdraw-first-receipt')
        first = self.ok(self.provider_client.post('/api/wallet/withdraw/', first_payload, format='json'))
        self.assertIn('预计打款人民币 ¥196', first['msg'])
        self.assertNotIn('实际到账', first['msg'])
        self.assertEqual(first['data']['request']['status'], 'PENDING')
        self.wallet.refresh_from_db()
        self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (40000, 20000))

        updated = self.bind('second-account-5678', original)
        second = self.ok(self.provider_client.post('/api/wallet/withdraw/', self.payload(updated, 'withdraw-second-receipt'), format='json'))
        self.assertEqual(second['data']['request']['status'], 'PENDING')
        first_id = first['data']['request']['id']
        claim = self.ok(self.staff_client.post(f'/api/admin/withdrawals/{first_id}/claim/'))['data']
        self.ok(self.staff_client.post(f'/api/admin/withdrawals/{first_id}/approve/',
                                       {'expected_claimed_at': claim['claimed_at']}, format='json'))
        self.record_platform_payment(first_id, 'LOCAL-TEST-TRANSFER', 19600)
        inbox = self.ok(self.provider_client.get('/api/messages/'))['data']['messages']
        self.assertEqual([message['title'] for message in inbox].count('提现已登记打款'), 1)
        rows = self.ok(self.provider_client.get('/api/wallet/withdraw/'))['data']['requests']
        history = {row['id']: row for row in rows}
        self.assertEqual((history[first_id]['status'], history[first_id]['payee_account'], history[first_id]['payout_reference']),
                         ('PAID', 'first-account-1234', 'LOCAL-TEST-TRANSFER'))
        self.assertEqual((history[second['data']['request']['id']]['status'], history[second['data']['request']['id']]['payee_account']),
                         ('PENDING', 'second-account-5678'))
        self.wallet.refresh_from_db()
        self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (20000, 20000))
        replay = self.provider_client.post('/api/wallet/withdraw/', first_payload, format='json').data
        self.assertEqual(replay['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(replay['fundResult'], first)
        self.assertEqual(WithdrawRequest.objects.filter(account=self.account).count(), 2)

    def test_conflicting_and_historical_receipts_do_not_prove_a_new_application(self):
        row = self.bind('local-account-4321')
        payload = self.payload(row, 'withdraw-original-request')
        self.ok(self.provider_client.post('/api/wallet/withdraw/', payload, format='json'))
        conflict = self.provider_client.post('/api/wallet/withdraw/', {**payload, 'amount': 21000}, format='json').data
        self.assertEqual(conflict['errorCode'], 'REQUEST_ID_CONFLICT')
        self.assertNotIn('fundResult', conflict)
        IdempotencyKey.objects.create(account=self.account, scope='withdraw', request_id='withdraw-historical')
        unknown = self.provider_client.post('/api/wallet/withdraw/', {**payload, 'client_request_id': 'withdraw-historical'}, format='json').data
        self.assertEqual(unknown['errorCode'], 'FUND_RESULT_UNAVAILABLE')
        self.assertNotIn('fundResult', unknown)
        self.wallet.refresh_from_db()
        self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (40000, 20000))
        self.assertEqual(WithdrawRequest.objects.filter(account=self.account).count(), 1)

    def test_platform_payment_preserves_actual_payout_cents(self):
        account = self.bind('local-account-1234')
        payload = {**self.payload(account, 'withdraw-cents'), 'amount': 20001}
        request = self.ok(self.provider_client.post('/api/wallet/withdraw/', payload, format='json'))['data']['request']
        self.assertEqual(request['actual_amount'], 19601)
        claim = self.ok(self.staff_client.post(f"/api/admin/withdrawals/{request['id']}/claim/"))['data']
        self.ok(self.staff_client.post(f"/api/admin/withdrawals/{request['id']}/approve/",
                                      {'expected_claimed_at': claim['claimed_at']}, format='json'))
        self.record_platform_payment(request['id'], 'LOCAL-CENTS-TEST', request['actual_amount'])
        payment = WithdrawalPlatformEvent.objects.get(withdrawal_id=request['id'], action='paid')
        self.assertEqual(payment.detail['paid_amount_fen'], 19601)
