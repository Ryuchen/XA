from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from console.models import AdminAuditLog
from console.recruitment_admission import PERMISSIONS
from engagement.models import RetirementAudit
from stores.context import store_context
from stores.db import transaction
from stores.models import Store
from stores.tests_hosts import xinan_store
from users.models import EscortProfile, RecruitmentAdmission, RecruitmentPosition, RecruitmentResult
from users.recruitment_eligibility import MISSING_CURRENT_ADMISSION, roster_recruitment_errors
from users.recruitment_readmission import lock_staff_reentry
from users.recruitment_reentry import review_prior_recruitment
from users import test_provider_registration as fixtures
from wallet.models import CashDepositTopup, Transaction, Wallet


INTAKE_URL = '/api/provider-registration/reentry/'
ASSESS = ('recruitment:view', 'registration:view', 'recruitment:assess')


class ReentryFixtures:
    url = fixtures.ProviderRegistrationTests.url
    setUp = fixtures.ProviderRegistrationTests.setUp
    payload = fixtures.ProviderRegistrationTests.payload
    picture = fixtures.ProviderRegistrationTests.picture
    identity = fixtures.ProviderRegistrationTests.identity
    submit = fixtures.ProviderRegistrationTests.submit
    authenticate_admin = fixtures.ProviderRegistrationTests.authenticate_admin

    def accepted(self, response):
        self.assertEqual(response.status_code, 201, getattr(response, 'data', None))
        return response.data['data']

    def seed_first_application(self, *, deposit_mode='EARNINGS'):
        actor = self.authenticate_admin([*PERMISSIONS, 'recruitment:assess', 'escort:retire'])
        position = RecruitmentPosition.objects.create(code='reentry-coach-fresh')
        self.rule = position.rules.create(version=1, title='隔离教练', accepting=True, validity_days=30, operator=actor,
                                          training_standard='训练要求', assessment_standard='考核要求')
        self.client.credentials()
        self.original = self.submit(position_code=position.code, expected_position_version=1,
                                    client_request_id='original-intake', deposit_mode=deposit_mode)
        self.results = f'/api/admin/recruitment/applications/{self.original.pk}/results/'
        self.admit = f'/api/admin/provider-registrations/{self.original.pk}/admit/'
        self.reentry = self.admit.replace('/admit/', '/reentry/')
        return self.authenticate_admin([*PERMISSIONS, 'recruitment:assess', 'escort:retire'])

    def seed_retired(self):
        actor = self.seed_first_application()
        self.original_results = self.record_pair('original')
        self.first_body = {'revision': self.original.revision, 'level_id': self.level.pk, 'identity_confirmed': True,
                           'assessment_result_id': self.original_results[1]['id'], 'client_request_id': 'original-admit'}
        self.first_receipt = self.accepted(self.client.post(self.admit, self.first_body, format='json'))
        self.original.refresh_from_db()
        self.account = self.original.account
        self.retire_and_rejoin(actor)
        self.account.refresh_from_db()
        self.owner = APIClient(HTTP_HOST=self.client.defaults.get('HTTP_HOST', 'testserver'),
                               HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])

    def record_pair(self, key, *, reentry=None):
        facts = {'passed': True, 'revision': self.original.revision, 'occurred_at': timezone.now().isoformat()}
        if reentry:
            facts.update(reentry_application_id=reentry['id'], revision=reentry['revision'])
        return [self.accepted(self.client.post(self.results, {**facts, 'stage': stage,
            'source_reference': f'{key}-{stage}', 'client_request_id': f'{key}-{stage}'}, format='json'))
                for stage in ('TRAINING', 'ASSESSMENT')]

    def submit_reentry(self, key='current-intake'):
        payload = {'position_code': self.rule.position.code, 'expected_position_version': self.rule.version,
                   'client_request_id': key}
        new = self.accepted(self.owner.post(INTAKE_URL, payload, format='json'))
        self.assertEqual(self.accepted(self.owner.post(INTAKE_URL, payload, format='json')), new)
        return new

    def admission_body(self, application, result_id):
        return {'reentry_application_id': application['id'], 'revision': application['revision'],
                'assessment_result_id': result_id, 'client_request_id': 'current-admission'}


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
                   LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=True)
class RecruitmentReadmissionTests(ReentryFixtures, APITestCase):
    databases = {'default', 'store_b'} | ({'store_a'} if settings.ISOLATED_CONTROL_PLANE else set())

    def setUp(self):
        if settings.ISOLATED_CONTROL_PLANE:
            store = Store.objects.create(slug='shenglang', name='声浪隔离复验', database_alias='store_a',
                                         status=Store.Status.ACTIVE, initialized_at=timezone.now())
            self.enterContext(store_context(store))
            self.client = APIClient(HTTP_HOST='sl.esports.club')
        super().setUp()

    def retire_and_rejoin(self, actor):
        cycle = self.account.business_cycle
        RetirementAudit.objects.create(account=self.account, operator=actor, business_cycle=cycle,
            reason='隔离退役记录', snapshot={'facts': {'account_id': self.account.pk, 'business_cycle': cycle},
                'receipt': {'request_id': 'original-retirement', 'confirmation_hash': 'a' * 64}})
        # SQLite starts at the state produced by the existing MySQL rejoin action.
        ClubAccount.objects.filter(pk=self.account.pk).update(business_cycle=cycle + 2)

    def test_owner_reapplies_and_fresh_current_results_admit_same_account_once(self):
        self.seed_retired()
        original_fields = (self.original.status, self.original.reviewer_id, self.original.reviewed_at,
                           self.original.revision, self.original.account_id)
        profile = EscortProfile.objects.get(account=self.account)
        profile.status = EscortProfile.Status.AVAILABLE
        profile.save(update_fields=['status'])
        self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), MISSING_CURRENT_ADMISSION)
        self.assertEqual(roster_recruitment_errors([self.account]), {self.account.pk: MISSING_CURRENT_ADMISSION})
        reentry = self.submit_reentry()
        self.assertEqual(self.client.get(self.reentry).data['data']['id'], reentry['id'])
        original = self.admission_body(reentry, self.original_results[1]['id'])
        self.assertEqual(self.client.post(self.admit, original, format='json').status_code, 409)
        self.assertEqual(RecruitmentAdmission.objects.count(), 1)
        self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), MISSING_CURRENT_ADMISSION)
        self.authenticate_admin(ASSESS)
        copied = self.client.post(self.results, {'reentry_application_id': reentry['id'], 'revision': reentry['revision'],
            'passed': True, 'occurred_at': timezone.now().isoformat(), 'stage': 'TRAINING',
            'source_reference': self.original_results[0]['source_reference'], 'client_request_id': 'reuse-original-source'},
            format='json')
        self.assertEqual(copied.status_code, 409, copied.data)
        training, assessment = self.record_pair('reexam', reentry=reentry)
        self.assertEqual(assessment['training_result_id'], training['id'])
        self.assertEqual(assessment['position_rule_id'], self.rule.pk)
        reviewer = self.authenticate_admin(PERMISSIONS)
        body = self.admission_body(reentry, assessment['id'])
        receipt = self.accepted(self.client.post(self.admit, body, format='json'))
        self.assertEqual((receipt['account_id'], receipt['business_cycle'], receipt['assessment_result_id']),
                         (self.account.pk, self.account.business_cycle, assessment['id']))
        self.assertEqual(self.accepted(self.client.post(self.admit, body, format='json')), receipt)
        self.assertEqual(self.client.post(self.admit, {**body, 'assessment_result_id': training['id']},
                                          format='json').status_code, 409)
        self.assertEqual(self.client.post(self.admit, {**body, 'client_request_id': 'another-admit'},
                                          format='json').status_code, 409)
        self.assertEqual(RecruitmentAdmission.objects.count(), 2)
        self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-admission').count(), 2)
        self.original.refresh_from_db()
        self.assertEqual((self.original.status, self.original.reviewer_id, self.original.reviewed_at,
                          self.original.revision, self.original.account_id), original_fields)
        prior = RecruitmentAdmission.objects.get(pk=self.first_receipt['admission_id'])
        self.assertEqual((prior.application_id, prior.business_cycle, prior.assessment_result_id),
                         (self.original.pk, self.first_receipt['business_cycle'], self.original_results[1]['id']))
        self.assertEqual(RecruitmentResult.objects.filter(application=self.original).count(), 2)
        progress = self.owner.get(INTAKE_URL).data['data']
        self.assertEqual(progress['status'], 'APPROVED')
        for field in ('assessment_result_id', 'source_reference', 'id_number_hash', 'retirement_id', 'admitted_by_id'):
            self.assertNotIn(field, progress)
        profile.refresh_from_db()
        self.assertEqual(profile.status, EscortProfile.Status.OFFLINE)
        self.assertEqual(roster_recruitment_errors([self.account]), {self.account.pk: ''})
        self.assertEqual(profile.order_acceptance_error(require_current_schedule=False), profile.wechat_acceptance_error())
        self.assertTrue(profile.wechat_acceptance_error())
        self.assertEqual(Wallet.objects.filter(account=self.account).count(), 1)
        self.assertFalse(CashDepositTopup.objects.exists())
        self.assertFalse(Transaction.objects.exists())
        cycle = self.account.business_cycle
        RetirementAudit.objects.create(account=self.account, operator=reviewer, business_cycle=cycle,
                                       reason='隔离下一次退役')
        ClubAccount.objects.filter(pk=self.account.pk).update(business_cycle=cycle + 1, license_membership_active=False)
        self.account.refresh_from_db()
        self.assertEqual(review_prior_recruitment(self.account, operator=reviewer, identity_hash=self.original.id_number_hash,
            position_code=self.rule.position.code, application_revision=self.original.revision), 'evidence_missing')
        self.assertIn(self.owner.get(INTAKE_URL).status_code, (401, 403))
        replay_after_cycle = self.client.post(self.admit, body, format='json')
        self.assertEqual(replay_after_cycle.status_code, 409, replay_after_cycle.data)
        self.assertEqual(RecruitmentAdmission.objects.count(), 2)

    def test_wrong_store_role_and_expired_assessment_fail_before_writing(self):
        self.seed_retired()
        denied = self.owner.post(INTAKE_URL, {'position_code': 'other-job', 'expected_position_version': 1,
                                            'client_request_id': 'wrong-position'}, format='json')
        self.assertEqual(denied.status_code, 409, denied.data)
        second = xinan_store()
        with store_context(second):
            same_id = ClubAccount.objects.create(pk=self.account.pk, username='foreign-reentry', account_type='PROVIDER')
        self.assertEqual(same_id.pk, self.account.pk)
        self.assertIn(self.owner.get(INTAKE_URL, HTTP_HOST='xa.esports.club').status_code, (401, 403))
        reentry = self.submit_reentry()
        self.authenticate_admin(ASSESS)
        _, assessment = self.record_pair('reexam', reentry=reentry)
        body = self.admission_body(reentry, assessment['id'])
        self.assertEqual(self.client.post(self.admit, body, format='json').status_code, 403)
        actor = self.authenticate_admin(PERMISSIONS)
        with patch('console.recruitment_admission.timezone.now',
                   return_value=RecruitmentResult.objects.get(pk=assessment['id']).valid_until):
            self.assertEqual(self.client.post(self.admit, body, format='json').status_code, 409)
        role = actor.admin_membership.roles.get()

        def revoke_before_locked_review(*args):
            role.permissions = list(ASSESS)
            role.save(update_fields=['permissions'])
            return lock_staff_reentry(*args)

        with patch('console.provider_registration.lock_staff_reentry', side_effect=revoke_before_locked_review) as locked:
            self.assertEqual(self.client.post(self.admit, body, format='json').status_code, 403)
        locked.assert_called_once()
        role.permissions = list(ASSESS)
        role.save(update_fields=['permissions'])
        self.assertEqual(self.client.post(self.admit, body, format='json').status_code, 403)
        self.assertEqual(RecruitmentAdmission.objects.count(), 1)
        self.assertEqual(self.owner.get(INTAKE_URL).data['data']['status'], 'PENDING')

    def test_rule_update_requires_new_revision_and_current_training(self):
        self.seed_retired()
        original_reentry = self.submit_reentry()
        _, old_assessment = self.record_pair('before-change', reentry=original_reentry)
        previous = self.rule
        self.rule = previous.position.rules.create(version=2, title=previous.title, accepting=True, validity_days=7,
            operator=previous.operator, training_standard='当前训练要求', assessment_standard=previous.assessment_standard)
        body = self.admission_body(original_reentry, old_assessment['id'])
        self.assertEqual(self.client.post(self.admit, body, format='json').status_code, 409)
        renewed = self.submit_reentry('intake-current-rule')
        self.assertEqual((renewed['id'], renewed['revision'], renewed['position_version']),
                         (original_reentry['id'], original_reentry['revision'] + 1, 2))
        self.assertEqual(self.client.post(self.admit, body, format='json').status_code, 409)
        _, new_assessment = self.record_pair('current-standards', reentry=renewed)
        self.assertEqual(new_assessment['position_rule_id'], self.rule.pk)
        current = self.accepted(self.client.post(self.admit, self.admission_body(renewed, new_assessment['id']), format='json'))
        self.assertEqual(current['assessment_result_id'], new_assessment['id'])
        self.assertTrue(RecruitmentResult.objects.filter(pk=old_assessment['id'], position_rule=previous, passed=True).exists())


@skipUnless('store_a' in settings.DATABASES and connections['store_a'].vendor == 'mysql'
            and settings.ISOLATED_CONTROL_PLANE, 'Requires two registered MySQL stores')
@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'], LEGACY_FORCE_AUTH_COMPAT=False,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, PROVIDER_RETIREMENT_ENABLED=True,
                   PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class RecruitmentReadmissionMySQLTests(ReentryFixtures, APITransactionTestCase):
    databases = {'default', 'store_a', 'store_b'}

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.store = Store.objects.create(slug='shenglang', name='声浪隔离复验', database_alias='store_a',
                                          status=Store.Status.ACTIVE, initialized_at=timezone.now())
        self.second = xinan_store()
        self.enterContext(store_context(self.store))
        self.client = APIClient(HTTP_HOST='sl.esports.club')
        super().setUp()

    def retire_and_rejoin(self, actor):
        from club_accounts.provider_retirement import preview_retirement, retire_provider
        cycle = self.account.business_cycle
        preview = preview_retirement(self.account, actor)
        self.assertTrue(preview['can_retire'], preview['facts']['blocking_reasons'])
        retired = retire_provider(self.account, actor, '隔离退役', preview['confirmation_token'],
                                  confirm=True, request_id='provider-retire-original')
        self.assertEqual(retired['business_cycle'], cycle + 1)
        self.account.refresh_from_db()
        self.assertFalse(self.account.license_membership_active)
        issue_account_tokens(self.account)
        self.account.refresh_from_db()
        self.assertEqual(self.account.business_cycle, cycle + 2)
        self.assertTrue(self.account.license_membership_active)

    def test_waiting_revocation_and_concurrent_same_key(self):
        self.seed_retired()
        with store_context(self.second):
            ClubAccount.objects.create(pk=self.account.pk, username='foreign-reentry', account_type='PROVIDER')
        self.assertIn(self.owner.get(INTAKE_URL, HTTP_HOST='xa.esports.club').status_code, (401, 403))
        current = self.submit_reentry()
        _, assessment = self.record_pair('real-rejoin-exam', reentry=current)
        body = self.admission_body(current, assessment['id'])
        operator = self.authenticate_admin(PERMISSIONS)
        role = operator.admin_membership.roles.get()
        token = issue_account_tokens(operator)[0]
        alias = self.store.database_alias

        def submit():
            try:
                with store_context(self.store):
                    client = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
                    response = client.post(self.admit, body, format='json')
                    return response.status_code, response.json()
            finally:
                connections[alias].close()
                connections['default'].close()

        def wait_for_account_lock(expected):
            deadline = monotonic() + 8
            while monotonic() < deadline:
                waiting = mysql_locking_sessions(connections[alias], ClubAccount._meta.db_table, row_id=self.account.pk)
                if len(waiting) == expected:
                    return
                sleep(.04)
            self.fail(f'Expected {expected} waiting requests for the current recruitment account')

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic():
                ClubAccount.objects.select_for_update().get(pk=self.account.pk)
                waiting = pool.submit(submit)
                wait_for_account_lock(1)
                role.permissions = [code for code in PERMISSIONS if code != 'recruitment:admit']
                role.save(update_fields=['permissions'])
            self.assertEqual(waiting.result(timeout=10)[0], 403)
            self.assertEqual(RecruitmentAdmission.objects.count(), 1)
            role.permissions = list(PERMISSIONS)
            role.save(update_fields=['permissions'])
            with transaction.atomic():
                ClubAccount.objects.select_for_update().get(pk=self.account.pk)
                first, second = pool.submit(submit), pool.submit(submit)
                wait_for_account_lock(2)
            receipt = first.result(timeout=10)
            self.assertEqual(receipt[0], 201, receipt[1])
            self.assertEqual(second.result(timeout=10), receipt)
        self.assertEqual(RecruitmentAdmission.objects.filter(account=self.account).count(), 2)
        self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-admission').count(), 2)
        self.assertFalse(Transaction.objects.exists())
