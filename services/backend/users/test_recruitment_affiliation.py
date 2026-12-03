from datetime import timedelta
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.db.models import F
from django.db.models.functions import Collate
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from console.models import AdminAuditLog
from console.recruitment_admission import PERMISSIONS, SCOPE
from console.reservation_deadlines import save_deadlines
from orders.models import Order, Reservation, ReservationClockReceipt, ReservationStatusLog
from orders.tests.factories import make_service, make_user, make_wallet
from orders.tests.test_reservation_api import LIST_URL, prepare_reservation_payment, slot
from stores.context import store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from users import test_recruitment_order_entry_mysql as order_entry
from users import test_recruitment_readmission as recruitment
from users.models import EscortProfile, ProviderRegistration, RecruitmentAdmission, RecruitmentResult
from users.provider_registration import identity_hash
from users.recruitment_eligibility import (
    MISSING_CURRENT_ADMISSION, recruitment_acceptance_error, roster_recruitment_errors,
)
from users.recruitment_models import RecruitmentReentryApplication
from wallet.models import CashDepositTopup, IdempotencyKey, Transaction, Wallet


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys()
            and connections['default'].vendor in {'sqlite', 'mysql'}
            and all(connections[alias].vendor == connections['default'].vendor for alias in ('store_a', 'store_b')),
            'Requires two isolated SQLite or registered MySQL stores and a separate control database')
@override_settings(
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'], LEGACY_FORCE_AUTH_COMPAT=False,
    WECHAT_MOCK_LOGIN=False, WECHAT_H5_APPID='wx-test', WECHAT_H5_SECRET='test-secret',
    WECHAT_H5_ALLOWED_ORIGINS=['https://sl.esports.club'], WECHAT_H5_AVATAR_SYNC_ENABLED=True,
    PROVIDER_WECHAT_GATE_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class RecruitmentAffiliationTests(recruitment.ReentryFixtures, APITestCase):
    databases = {'default', 'store_a', 'store_b'}
    retire_and_rejoin = recruitment.RecruitmentReadmissionTests.retire_and_rejoin
    success = order_entry.ReadmittedOrderEntryTests.success
    wechat_callback = order_entry.ReadmittedOrderEntryTests.wechat_callback

    def setUp(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪隔离复验', 'database_alias': 'store_a', 'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })
        self.enterContext(store_context(store))
        self.host = 'sl.esports.club'
        self.client = APIClient(HTTP_HOST=self.host)
        super().setUp()

    def test_first_admission_rejects_mismatched_digest_without_claiming_request(self):
        actor = self.seed_first_application(deposit_mode='CASH')
        _, assessment = self.record_pair('first-identity')
        body = {'revision': self.original.revision, 'level_id': self.level.pk, 'identity_confirmed': True,
                'deposit_confirmed': True, 'deposit_paid': self.original.deposit_required,
                'assessment_result_id': assessment['id'], 'client_request_id': 'first-admission'}
        self.assertGreater(body['deposit_paid'], 0)
        digest = self.original.id_number_hash
        lookalike = digest.translate(str.maketrans('0123456789', '０１２３４５６７８９'))
        self.assertNotEqual(digest.encode(), lookalike.encode())

        application = ProviderRegistration.objects.filter(pk=self.original.pk)
        results = RecruitmentResult.objects.filter(application=self.original)
        assessment_result = results.filter(pk=assessment['id'])
        admission_audit = AdminAuditLog.objects.filter(path=self.admit)
        request_key = IdempotencyKey.objects.filter(account=actor, request_id=body['client_request_id'])
        opening_wallets = list(Wallet.objects.order_by('pk').values_list('pk', 'balance'))
        for scenario, original_digest, result_digest in (
            ('lookalike', digest, lookalike),
            ('empty', '', ''),
        ):
            with self.subTest(scenario=scenario):
                application.update(id_number_hash=original_digest)
                results.update(identity_hash=original_digest)
                assessment_result.update(identity_hash=result_digest)
                if scenario == 'lookalike' and connections['store_a'].vendor == 'mysql':
                    self.assertTrue(assessment_result.alias(ordinary_digest=Collate(
                        'identity_hash', 'utf8mb4_unicode_ci',
                    )).filter(ordinary_digest=F('application__id_number_hash')).exists())
                denied = self.client.post(self.admit, body, format='json')
                self.assertEqual(denied.status_code, 409, denied.data)
                current = application.get()
                self.assertEqual((current.status, current.account_id), ('PENDING', None))
                self.assertFalse(RecruitmentAdmission.objects.exists())
                self.assertFalse(admission_audit.exists())
                self.assertFalse(request_key.exists())
                self.assertFalse(ClubAccount.objects.filter(username=current.username).exists())
                self.assertFalse(EscortProfile.objects.exists())
                self.assertEqual(list(Wallet.objects.order_by('pk').values_list('pk', 'balance')), opening_wallets)
                self.assertFalse(CashDepositTopup.objects.exists())
                self.assertFalse(Transaction.objects.exists())

        application.update(id_number_hash=digest)
        results.update(identity_hash=digest)
        receipt = self.accepted(self.client.post(self.admit, body, format='json'))
        self.assertEqual(self.accepted(self.client.post(self.admit, body, format='json')), receipt)
        self.assertEqual(RecruitmentAdmission.objects.get(application=self.original).pk, receipt['admission_id'])
        self.assertEqual(admission_audit.count(), 1)
        self.assertEqual(request_key.get().scope, SCOPE)
        deposit = CashDepositTopup.objects.get(source_registration=self.original)
        self.assertEqual((deposit.account_id, deposit.amount), (receipt['account_id'], body['deposit_paid']))
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(deposit.platform_transaction.balance_after - deposit.platform_transaction.balance_before,
                         deposit.platform_transaction.amount)

    def test_original_admission_replay_and_reentry_intake_require_original_identity(self):
        self.seed_retired()
        original_rule = self.rule
        self.rule = original_rule.position.rules.create(
            version=2, title=original_rule.title, accepting=True, validity_days=7,
            operator=original_rule.operator, training_standard='新版培训要求', assessment_standard='新版考核要求',
        )
        self.assertEqual(self.accepted(self.client.post(self.admit, self.first_body, format='json')), self.first_receipt)

        application = ProviderRegistration.objects.filter(pk=self.original.pk)
        assessment = RecruitmentResult.objects.filter(pk=self.original_results[1]['id'])
        digest = self.original.id_number_hash
        lookalike = digest.translate(str.maketrans('0123456789', '０１２３４５６７８９'))
        self.assertNotEqual(digest.encode(), lookalike.encode())
        key = 'verified-original-intake'
        intake = {'position_code': self.rule.position.code, 'expected_position_version': self.rule.version,
                  'client_request_id': key}
        for scenario, original_digest, assessed_digest in (
            ('lookalike', digest, lookalike),
            ('empty', '', ''),
        ):
            application.update(id_number_hash=original_digest)
            assessment.update(identity_hash=assessed_digest)
            if scenario == 'lookalike' and connections['store_a'].vendor == 'mysql':
                self.assertTrue(assessment.alias(ordinary_digest=Collate(
                    'identity_hash', 'utf8mb4_unicode_ci',
                )).filter(ordinary_digest=F('application__id_number_hash')).exists())
            with self.subTest(scenario=scenario, operation='original-replay'):
                replay = self.client.post(self.admit, self.first_body, format='json')
                self.assertEqual(replay.status_code, 409, replay.data)
            with self.subTest(scenario=scenario, operation='reentry-intake'):
                denied = self.owner.post(recruitment.INTAKE_URL, intake, format='json')
                self.assertEqual(denied.status_code, 409, denied.data)
                self.assertFalse(RecruitmentReentryApplication.objects.filter(account=self.account).exists())
                self.assertFalse(IdempotencyKey.objects.filter(account=self.account, request_id=key).exists())
                self.assertEqual(RecruitmentAdmission.objects.filter(account=self.account).count(), 1)
                self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-admission').count(), 1)
                self.assertFalse(CashDepositTopup.objects.exists())
                self.assertFalse(Transaction.objects.exists())

        application.update(id_number_hash=digest)
        assessment.update(identity_hash=digest)
        self.assertEqual(self.accepted(self.client.post(self.admit, self.first_body, format='json')), self.first_receipt)
        current = self.submit_reentry(key)
        self.assertEqual(current['position_version'], self.rule.version)
        self.assertEqual(assessment.get().position_rule_id, original_rule.pk)
        self.assertEqual(RecruitmentAdmission.objects.filter(account=self.account).count(), 1)
        self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-admission').count(), 1)
        self.assertFalse(Transaction.objects.exists())

    def test_readmission_replay_owner_progress_and_worker_require_same_identity(self):
        self.seed_retired()
        current = self.submit_reentry()
        _, assessment = self.record_pair('current-identity', reentry=current)
        body = self.admission_body(current, assessment['id'])
        actor = self.authenticate_admin(PERMISSIONS)
        digest = self.original.id_number_hash
        lookalike = digest.translate(str.maketrans('0123456789', '０１２３４５６７８９'))
        self.assertNotEqual(digest.encode(), lookalike.encode())
        result = RecruitmentResult.objects.filter(pk=assessment['id'])
        result.update(identity_hash=lookalike)
        denied = self.client.post(self.admit, body, format='json')
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertFalse(RecruitmentAdmission.objects.filter(reentry_application_id=current['id']).exists())
        self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-admission').count(), 1)
        self.assertFalse(IdempotencyKey.objects.filter(account=actor, scope=SCOPE).exists())
        self.assertFalse(CashDepositTopup.objects.exists())
        self.assertFalse(Transaction.objects.exists())
        result.update(identity_hash=digest)
        receipt = self.accepted(self.client.post(self.admit, body, format='json'))
        self.assertEqual((receipt['account_id'], receipt['business_cycle'], receipt['assessment_result_id']),
                         (self.account.pk, self.account.business_cycle, assessment['id']))

        profile = EscortProfile.objects.get(account=self.account)
        self.wechat_callback('bind_wechat', profile)
        self.wechat_callback('sync_avatar', profile)
        self.success(self.owner.post('/api/users/escorts/status/', {'status': 'AVAILABLE'}, format='json'))
        profile.refresh_from_db()
        self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), '')
        me = '/api/users/escorts/me/'
        owner_profile = self.success(self.owner.get(me))
        self.assertEqual(owner_profile['display_name'], profile.display_name)
        self.assertEqual(owner_profile['status'], 'AVAILABLE')
        progress = self.success(self.owner.get(recruitment.INTAKE_URL))
        self.assertEqual((progress['id'], progress['status'], progress['assessment']['passed']),
                         (current['id'], 'APPROVED', True))

        original = ProviderRegistration.objects.filter(pk=self.original.pk)
        different_digest = identity_hash(self.identity('002'))
        self.assertNotEqual(digest, different_digest)

        with store_context(xinan_store()) as second:
            neighbour = ClubAccount.objects.create(pk=self.account.pk, username='foreign-reentry',
                                                   account_type='PROVIDER', business_cycle=self.account.business_cycle)
        for scenario, original_digest, result_digest in (
            ('other-identity', digest, different_digest),
            ('lookalike', digest, lookalike),
            ('empty', '', ''),
            ('noncanonical', digest.upper(), digest.upper()),
        ):
            with self.subTest(scenario=scenario):
                original.update(id_number_hash=original_digest)
                result.update(identity_hash=result_digest)
                if scenario == 'lookalike' and connections['store_a'].vendor == 'mysql':
                    self.assertTrue(result.alias(ordinary_digest=Collate('identity_hash', 'utf8mb4_unicode_ci')).filter(
                        ordinary_digest=F('reentry_application__original_application__id_number_hash'),
                    ).exists())
                self.assertEqual(self.client.post(self.admit, body, format='json').status_code, 409)
                self.assertEqual(self.owner.get(recruitment.INTAKE_URL).status_code, 409)
                self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), MISSING_CURRENT_ADMISSION)
                self.assertEqual(roster_recruitment_errors([self.account]), {self.account.pk: MISSING_CURRENT_ADMISSION})
                with store_context(second):
                    self.assertEqual(recruitment_acceptance_error(neighbour), '')
                    self.assertEqual(roster_recruitment_errors([neighbour]), {neighbour.pk: ''})

        original.update(id_number_hash=digest)
        result.update(identity_hash=digest)
        self.assertEqual(self.accepted(self.client.post(self.admit, body, format='json')), receipt)
        self.assertEqual(self.success(self.owner.get(recruitment.INTAKE_URL)), progress)
        self.assertEqual(self.success(self.owner.get(me)), owner_profile)
        self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), '')
        self.assertEqual(roster_recruitment_errors([self.account]), {self.account.pk: ''})
        self.assertIn(self.owner.get(me, HTTP_HOST='xa.esports.club').status_code, (401, 403))
        self.assertIn(self.client.post(self.admit, body, format='json', HTTP_HOST='xa.esports.club').status_code,
                      (401, 403))
        self.assertEqual(RecruitmentAdmission.objects.filter(account=self.account).count(), 2)
        self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-admission').count(), 2)
        self.assertEqual(IdempotencyKey.objects.filter(account=actor, scope=SCOPE).count(), 1)
        self.assertEqual(Wallet.objects.filter(account=self.account).count(), 1)
        self.assertFalse(CashDepositTopup.objects.exists())
        self.assertFalse(Transaction.objects.exists())

    def test_detached_application_blocks_new_decision_but_keeps_confirmed_reservation(self):
        self.seed_retired()
        current = self.submit_reentry()
        _, assessment = self.record_pair('current-affiliation', reentry=current)
        admission_body = self.admission_body(current, assessment['id'])
        admitted = self.accepted(self.client.post(self.admit, admission_body, format='json'))
        self.assertEqual(admitted['business_cycle'], self.account.business_cycle)
        profile = EscortProfile.objects.get(account=self.account)
        self.wechat_callback('bind_wechat', profile)
        self.wechat_callback('sync_avatar', profile)
        self.success(self.owner.post('/api/users/escorts/status/', {'status': 'AVAILABLE'}, format='json'))

        buyer = make_user()
        buyer_account = get_or_create_account_for_legacy_user(buyer)
        link_legacy_relations(buyer, buyer_account)
        wallet = make_wallet(buyer, balance=100000)
        wallet.account = buyer_account
        wallet.save(update_fields=['account'])
        prepare_reservation_payment(buyer_account)
        boss = APIClient(HTTP_HOST=self.host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(buyer_account)[0])
        service = make_service(price=1000)
        save_deadlines(30, 60, 0, lambda *_: None)

        def invite(day):
            start = slot(days_ahead=day)
            response = boss.post(LIST_URL, {'provider_account_id': self.account.pk, 'service_id': service.pk,
                                          'start_time': start.isoformat(),
                                          'end_time': (start + timedelta(hours=1)).isoformat(), 'game_rounds': 1},
                                 format='json')
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data['data']['id']

        prior_id, pending_id = invite(1), invite(2)
        prior_confirm = f'{LIST_URL}{prior_id}/confirm/'
        pending_confirm = f'{LIST_URL}{pending_id}/confirm/'
        self.success(self.owner.post(prior_confirm, {'decision_key': 'prior-confirmation'}, format='json'))
        decision = {'decision_key': 'pending-confirmation'}

        original = ProviderRegistration.objects.filter(pk=self.original.pk)
        # Simulate the missing link in this disposable store. Both admissions stay on file.
        original.update(account=None)
        denied = self.owner.post(pending_confirm, decision, format='json')
        self.assertEqual((denied.status_code, denied.data.get('code'), denied.data.get('msg')),
                         (400, 400, MISSING_CURRENT_ADMISSION))
        pending = Reservation.objects.get(pk=pending_id)
        self.assertEqual((pending.status, pending.confirmed_at), (Reservation.Status.PENDING, None))
        self.assertFalse(ReservationStatusLog.objects.filter(reservation=pending, action='CONFIRM').exists())
        self.assertFalse(ReservationClockReceipt.objects.filter(reservation=pending, action='CONFIRM').exists())
        self.assertFalse(Order.objects.exists())
        self.assertIsNone(original.get().account_id)
        profile.refresh_from_db()
        self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), MISSING_CURRENT_ADMISSION)
        self.assertEqual(roster_recruitment_errors([self.account]), {self.account.pk: MISSING_CURRENT_ADMISSION})
        with store_context(xinan_store()):
            neighbour = ClubAccount.objects.create(pk=self.account.pk, username='legacy-provider', account_type='PROVIDER',
                                                   business_cycle=self.account.business_cycle)
            self.assertEqual(recruitment_acceptance_error(neighbour), '')
            self.assertEqual(roster_recruitment_errors([neighbour]), {neighbour.pk: ''})

        converted = self.success(boss.post(f'{LIST_URL}{prior_id}/convert/',
                                           {'client_request_id': 'prior-confirmed-conversion'}, format='json'))
        order = Order.objects.get(pk=converted['order']['id'])
        self.assertEqual((order.provider_account_id, order.payment_status, order.status),
                         (self.account.pk, Order.PaymentStatus.PAID, Order.Status.GRABBED))

        # Restore the original relationship, then recover the existing recruitment receipt.
        original.update(account=self.account)
        self.assertEqual(self.accepted(self.client.post(self.admit, admission_body, format='json')), admitted)
        confirmed = self.success(self.owner.post(pending_confirm, decision, format='json'))
        self.assertEqual(confirmed['status'], Reservation.Status.CONFIRMED)
        self.assertEqual(self.success(self.owner.post(pending_confirm, decision, format='json')), confirmed)
        self.assertEqual(ReservationClockReceipt.objects.filter(reservation=pending, action='CONFIRM').count(), 1)
        self.assertEqual(ReservationStatusLog.objects.filter(reservation=pending, action='CONFIRM').count(), 1)
        self.assertEqual(RecruitmentAdmission.objects.filter(account=self.account).count(), 2)
        self.assertTrue(RecruitmentResult.objects.filter(pk=self.original_results[1]['id'], passed=True).exists())
