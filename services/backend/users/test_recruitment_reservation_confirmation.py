from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from orders.models import Reservation, ReservationStatusLog
from orders.tests.test_reservation_api import LIST_URL, ReservationApiTestBase
from users.models import ProviderRegistration, RecruitmentAdmission, RecruitmentPosition, RecruitmentResult
from users.recruitment_eligibility import MISSING_CURRENT_ADMISSION


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=False)
class RecruitmentReservationConfirmationTests(ReservationApiTestBase):
    def login(self, account):
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def record_admission(self, cycle):
        position = RecruitmentPosition.objects.create(code='reservation-coach')
        rule = position.rules.create(
            version=1, title='预约教练', accepting=True, validity_days=30, operator=self.staff_account,
            training_standard='训练要求', assessment_standard='考核要求',
        )
        application = ProviderRegistration.objects.create(
            username='recruited-provider', id_number_hash='b' * 64, account=self.provider_account,
            status=ProviderRegistration.Status.APPROVED, recruitment_rule=rule,
        )
        earned = timezone.now()
        facts = {'application': application, 'position_rule': rule, 'identity_hash': application.id_number_hash,
                 'application_revision': 1, 'occurred_at': earned, 'recorded_by': self.staff_account, 'passed': True}
        training = RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.TRAINING,
            source_reference='synthetic-reservation-training')
        assessment = RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.ASSESSMENT,
            source_reference='synthetic-reservation-exam', training_result=training, valid_until=earned + timedelta(days=30))
        RecruitmentAdmission.objects.create(
            application=application, account=self.provider_account, business_cycle=cycle,
            assessment_result=assessment, admitted_by=self.staff_account, admitted_at=earned,
        )

    def test_pending_invitation_for_current_account_cycle_rejects_old_recruitment_admission(self):
        previous_cycle = self.provider_account.business_cycle
        ClubAccount.objects.filter(pk=self.provider_account.pk).update(business_cycle=previous_cycle + 1)
        self.provider_account.refresh_from_db()
        self.login(self.boss_account)
        booking = self.create_reservation_via_api()
        self.assertEqual(booking.provider_business_cycle, self.provider_account.business_cycle)
        # Simulate previously unlinked recruitment evidence being backfilled
        # while an invitation is pending, without bypassing the create API.
        self.record_admission(previous_cycle)

        self.login(self.provider_account)
        result = self.client.post(f'{LIST_URL}{booking.pk}/confirm/', {}, format='json')
        self.assertEqual((result.status_code, result.data['code']), (400, 400), result.data)
        self.assertEqual(result.data['msg'], MISSING_CURRENT_ADMISSION)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Reservation.Status.PENDING)
        self.assertIsNone(booking.confirmed_at)
        self.assertFalse(ReservationStatusLog.objects.filter(
            reservation=booking, action=ReservationStatusLog.Action.CONFIRM,
        ).exists())
