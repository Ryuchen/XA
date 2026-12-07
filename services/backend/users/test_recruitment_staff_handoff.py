from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from orders.models import OrderPrestartHandoff
from orders.tests import test_prestart_handoff as handoff
from users.models import ProviderRegistration, RecruitmentPosition
from users.recruitment_eligibility import MISSING_CURRENT_ADMISSION


@override_settings(PRESTART_HANDOFF_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class RecruitmentStaffHandoffTests(APITransactionTestCase):
    setUp = handoff.PrestartHandoffTest.setUp
    login = handoff.PrestartHandoffTest.login
    ok = handoff.PrestartHandoffTest.ok
    recharge = handoff.PrestartHandoffTest.recharge
    new_order = handoff.PrestartHandoffTest.new_order
    replacement = handoff.PrestartHandoffTest.replacement
    transfer = handoff.PrestartHandoffTest.transfer

    def test_staff_cannot_replace_provider_with_recruited_account_without_admission(self):
        order = self.new_order()
        recruited = self.replacement('无录取凭证的招聘申请陪玩')
        historical = self.replacement('未走岗位招聘的历史陪玩')
        position = RecruitmentPosition.objects.create(code='handoff-coach')
        rule = position.rules.create(
            version=1, title='改派教练', accepting=True, validity_days=30, operator=self.accounts[self.admin.pk],
            training_standard='训练要求', assessment_standard='考核要求',
        )
        ProviderRegistration.objects.create(
            username='recruited-provider', id_number_hash='b' * 64, account=self.accounts[recruited.pk],
            status=ProviderRegistration.Status.APPROVED, recruitment_rule=rule,
        )
        before = (order.status, order.provider_account_id, order.payment_status, order.transactions.count())
        rejected = self.transfer(order.pk, self.provider, recruited)
        self.assertNotEqual(rejected.data['code'], 0, rejected.data)
        self.assertEqual(rejected.data['msg'], MISSING_CURRENT_ADMISSION, rejected.data)
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.provider_account_id, order.payment_status, order.transactions.count()), before,
        )
        self.assertFalse(OrderPrestartHandoff.objects.filter(order=order).exists())
        self.ok(self.transfer(order.pk, self.provider, historical))
        order.refresh_from_db()
        self.assertEqual(order.provider_account_id, self.accounts[historical.pk].pk)
        self.assertEqual(OrderPrestartHandoff.objects.filter(order=order).count(), 1)
