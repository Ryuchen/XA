from datetime import timedelta
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from club_accounts.models import ClubAccount
from console.recruitment_admission import PERMISSIONS
from console.reservation_deadlines import save_deadlines
from orders.models import Reservation, ReservationClockReceipt, ReservationStatusLog
from orders.tests.factories import make_service
from stores.context import store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from users import test_recruitment_order_entry_mysql as order_entry
from users import test_recruitment_readmission as recruitment
from users.models import EscortProfile, RecruitmentAdmission, RecruitmentResult
from users.recruitment_eligibility import MISSING_CURRENT_ADMISSION


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES and 'store_b' in settings.DATABASES
            and all(connections[alias].vendor == 'sqlite' for alias in ('default', 'store_a', 'store_b')),
            'Requires two isolated SQLite stores and a separate control database')
@override_settings(
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'], LEGACY_FORCE_AUTH_COMPAT=False,
    WECHAT_MOCK_LOGIN=False, WECHAT_H5_APPID='wx-test', WECHAT_H5_SECRET='test-secret',
    WECHAT_H5_ALLOWED_ORIGINS=['https://sl.esports.club', 'https://xa.esports.club'],
    WECHAT_H5_AVATAR_SYNC_ENABLED=True, PROVIDER_WECHAT_GATE_ENABLED=True,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class ReentryReservationConfirmationTests(recruitment.ReentryFixtures, APITestCase):
    databases = {'default', 'store_a', 'store_b'}
    retire_and_rejoin = recruitment.RecruitmentReadmissionTests.retire_and_rejoin
    success = order_entry.ReadmittedOrderEntryTests.success
    wechat_callback = order_entry.ReadmittedOrderEntryTests.wechat_callback

    def setUp(self):
        self.first, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪隔离复验', 'database_alias': 'store_a', 'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })
        self.second = xinan_store()

    def seed_pending_confirmation(self, host):
        self.host = host
        self.client = APIClient(HTTP_HOST=host)
        recruitment.ReentryFixtures.setUp(self)
        self.seed_retired()
        previous = self.rule
        old_intake = self.submit_reentry()
        _, old_assessment = self.record_pair('before-rule-change', reentry=old_intake)
        self.rule = previous.position.rules.create(
            version=2, title=previous.title, accepting=True, validity_days=7, operator=previous.operator,
            training_standard='当前培训要求', assessment_standard='当前考核要求',
        )
        current = self.submit_reentry('current-rule-intake')
        self.assertEqual((current['id'], current['business_cycle'], current['revision'], current['position_version']),
                         (old_intake['id'], old_intake['business_cycle'], old_intake['revision'] + 1, 2))
        profile = EscortProfile.objects.get(account=self.account)
        self.wechat_callback('bind_wechat', profile)
        start = timezone.now() + timedelta(days=1)
        rules = save_deadlines(30, 60, 0, lambda *_: None)
        # Seed the pending row for this cycle to test confirmation independently of invitation eligibility.
        buyer = ClubAccount.objects.create_account(username='reentry-reservation-buyer', account_type='BOSS')
        booking = Reservation.objects.create(
            reservation_no='REENTRY-RESERVATION', customer_account=buyer, customer_business_cycle=buyer.business_cycle,
            provider_account=self.account, provider_business_cycle=self.account.business_cycle,
            service=make_service(price=1000), start_time=start, end_time=start + timedelta(hours=1),
            confirmation_deadline=timezone.now() + timedelta(minutes=30),
            confirmation_timeout_minutes=rules['confirmation_minutes'], confirmation_config_version=rules['version'],
        )
        return booking, profile, current, old_assessment

    def test_old_pass_and_current_failure_cannot_confirm_same_cycle_reservation(self):
        booking_ids = []
        for store, host, passed in ((self.second, 'xa.esports.club', True), (self.first, 'sl.esports.club', False)):
            with self.subTest(store=store.slug), store_context(store):
                booking, profile, current, old_assessment = self.seed_pending_confirmation(host)
                booking_ids.append((self.account.pk, booking.pk, self.account.business_cycle))
                url = f'/api/orders/reservations/{booking.pk}/confirm/'
                decision = {'decision_key': 'confirm-current-reentry'}
                if not passed:
                    self.wechat_callback('sync_avatar', profile)
                    denied = self.owner.post(url, decision, format='json')
                    self.assertEqual((denied.status_code, denied.data.get('msg')), (400, MISSING_CURRENT_ADMISSION))

                facts = dict(reentry_application_id=current['id'], revision=current['revision'])
                for stage in ('TRAINING', 'ASSESSMENT'):
                    assessment = self.accepted(self.client.post(self.results, {
                        **facts, 'stage': stage, 'passed': stage == 'TRAINING' or passed,
                        'occurred_at': timezone.now().isoformat(),
                        'source_reference': f'current-rule-{stage}', 'client_request_id': f'current-rule-{stage}',
                    }, format='json'))
                admission = self.client.post(self.admit, self.admission_body(current, assessment['id']), format='json')
                self.assertEqual(admission.status_code, 201 if passed else 409, admission.data)
                response = self.owner.post(url, decision, format='json')
                if passed:
                    self.assertEqual((response.status_code, response.data.get('msg')),
                                     (400, '首次接单前请从本人微信获取头像'))
                    self.wechat_callback('sync_avatar', profile)
                    confirmed = self.owner.post(url, decision, format='json')
                    self.assertEqual(confirmed.status_code, 200, confirmed.data)
                    booking.refresh_from_db()
                    self.assertEqual(booking.status, Reservation.Status.CONFIRMED)
                    self.assertTrue(ReservationStatusLog.objects.filter(reservation=booking, action='CONFIRM').exists())
                else:
                    self.assertEqual((response.status_code, response.data.get('msg')), (400, MISSING_CURRENT_ADMISSION))
                    booking.refresh_from_db()
                    self.assertEqual((booking.status, booking.confirmed_at), (Reservation.Status.PENDING, None))
                    self.assertFalse(ReservationStatusLog.objects.filter(reservation=booking, action='CONFIRM').exists())
                    self.assertFalse(ReservationClockReceipt.objects.filter(reservation=booking, action='CONFIRM').exists())
                    self.assertFalse(RecruitmentAdmission.objects.filter(
                        account=self.account, business_cycle=self.account.business_cycle).exists())
                self.assertTrue(RecruitmentResult.objects.filter(pk=old_assessment['id'], passed=True).exists())
                self.assertTrue(RecruitmentAdmission.objects.filter(pk=self.first_receipt['admission_id'],
                    assessment_result_id=self.original_results[1]['id']).exists())
                order_entry.emit('reentry-reservation', store=store.slug, provider=self.account.pk,
                                 cycle=self.account.business_cycle, reservation=booking.pk,
                                 revision=current['revision'], old_exam=old_assessment['id'], exam=assessment['id'],
                                 passed=assessment['passed'], admission_http=admission.status_code,
                                 decision=decision['decision_key'], initial_decision_http=response.status_code,
                                 final_status=booking.status)
        self.assertEqual(booking_ids[:1], booking_ids[1:])
