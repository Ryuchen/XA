from datetime import timedelta
from tempfile import TemporaryDirectory

from django.test import override_settings
from django.utils import timezone

from club_accounts.tokens import issue_account_tokens
from orders.models import Order, OrderApplication
from orders.tests.factories import make_order
from orders.tests.test_reservation_api import ReservationApiTestBase
from users.models import ProviderRegistration, RecruitmentPosition
from users.recruitment_eligibility import MISSING_CURRENT_ADMISSION
from users.test_voice_recordings import audio_file


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=False)
class RecruitmentPaidApplicationTests(ReservationApiTestBase):
    def make_selection_order(self):
        order = make_order(self.boss, service=self.service, customer_account=self.boss_account,
                           requires_boss_selection=True)
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(hours=1))
        return order

    def test_paid_order_application_rejects_recruited_provider_without_admission(self):
        historical = self.make_selection_order()
        recruited = self.make_selection_order()
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider_account)[0])
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            uploaded = self.client.post('/api/users/recordings/', {
                'audio': audio_file(), 'title': '隔离测试录音', 'client_request_id': 'recruitment-apply-voice',
            }, format='multipart')
            self.assertEqual(uploaded.data['code'], 0, uploaded.data)
            request = {'recording_id': uploaded.data['data']['id']}

            def application(order):
                return self.client.post(f'/api/orders/orders/{order.pk}/grab/', request, format='json')

            self.assertEqual(application(historical).data['code'], 0)
            self.assertTrue(OrderApplication.objects.filter(order=historical, applicant=self.provider_account).exists())

            position = RecruitmentPosition.objects.create(code='application-coach')
            rule = position.rules.create(
                version=1, title='报名教练', accepting=True, validity_days=30, operator=self.staff_account,
                training_standard='训练要求', assessment_standard='考核要求',
            )
            # Incomplete recruitment linkage is a synthetic fixture; the
            # application endpoint must not treat it as a valid admission.
            ProviderRegistration.objects.create(
                username='recruited-provider', id_number_hash='b' * 64, account=self.provider_account,
                status=ProviderRegistration.Status.APPROVED, recruitment_rule=rule,
            )
            rejected = application(recruited)
            self.assertEqual(rejected.data['code'], 400, rejected.data)
            self.assertEqual(rejected.data['msg'], MISSING_CURRENT_ADMISSION)
            self.assertFalse(OrderApplication.objects.filter(order=recruited).exists())
            recruited.refresh_from_db()
            self.assertEqual(recruited.status, Order.Status.PENDING)
            self.assertIsNone(recruited.provider_account_id)
