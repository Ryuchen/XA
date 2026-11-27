from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from unittest.mock import patch

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from users.recruitment_models import RecruitmentPosition
from wallet.models import IdempotencyKey


@override_settings(ALLOWED_HOSTS=['*'], LEGACY_FORCE_AUTH_COMPAT=False)
class RecruitmentPositionRulesTests(TestCase):
    databases = {'default', 'store_b'}
    path = '/api/admin/recruitment/positions/teamplay/'

    def staff(self, store, perms):
        with store_context(store):
            user = make_console_user(perms)
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            return APIClient(HTTP_HOST='admin.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def test_position_rules_are_versioned_and_scoped_to_the_current_store(self):
        first, second = resolve_store(), xinan_store()
        writer = self.staff(first, ['recruitment:view', 'recruitment:config'])
        viewer = self.staff(first, ['recruitment:view'])
        second_writer = self.staff(second, ['recruitment:view', 'recruitment:config'])
        payload = {'title': '双陪教练', 'training_standard': '完成本店服务和安全培训',
                   'assessment_standard': '通过身份与玩法实操检查', 'validity_days': 180, 'accepting': True,
                   'expected_version': 0, 'client_request_id': 'same-recruitment-config'}
        self.assertEqual(viewer.put(self.path, payload, format='json').status_code, 403)
        first_saved = writer.put(self.path, payload, format='json')
        self.assertEqual(first_saved.status_code, 200, first_saved.content)
        self.assertEqual(first_saved.data['data']['version'], 1)
        self.assertEqual(second_writer.get(self.path).status_code, 404)
        second_saved = second_writer.put(self.path, {**payload, 'title': '兴安岗位'}, format='json')
        self.assertEqual(second_saved.status_code, 200, second_saved.content)
        self.assertEqual(second_saved.data['data']['title'], '兴安岗位')

        changed = {'accepting': False, 'expected_version': 1, 'client_request_id': 'recruitment-stop'}
        closed = writer.put(self.path, {**payload, **changed}, format='json')
        self.assertEqual(closed.status_code, 200, closed.content)
        self.assertEqual((closed.data['data']['version'], closed.data['data']['accepting']), (2, False))
        stale = writer.put(self.path, {**payload, 'client_request_id': 'stale-new-rule'}, format='json')
        self.assertEqual(stale.status_code, 409, stale.content)
        conflict = writer.put(self.path, {**payload, 'title': '另一个岗位'}, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.content)
        replay = writer.put(self.path, payload, format='json')
        self.assertEqual(replay.data['data'], {**first_saved.data['data'], 'replayed': True})
        self.assertEqual(viewer.get(self.path, {'version': 1}).data['data'], first_saved.data['data'])
        self.assertEqual(viewer.get(self.path).data['data'], closed.data['data'])
        self.assertEqual(second_writer.get(self.path).data['data'], second_saved.data['data'])
        self.assertEqual(viewer.get('/api/admin/recruitment/positions/').data['data']['total'], 1)
        for store, count in ((first, 2), (second, 1)):
            with store_context(store):
                self.assertEqual(AdminAuditLog.objects.filter(resource='recruitment-position').count(), count)
                self.assertEqual(AdminAuditLog.objects.filter(path=self.path, status_code=200).count(), count)

    def test_audit_failure_rolls_back_position_version_and_request_key(self):
        store = resolve_store()
        writer = self.staff(store, ['recruitment:view', 'recruitment:config'])
        payload = {'title': '测试岗位', 'training_standard': '完成门店课程',
                   'assessment_standard': '通过实操', 'validity_days': 60, 'accepting': True,
                   'expected_version': 0, 'client_request_id': 'recruitment-audit-retry'}
        with patch('console.recruitment_position_rules.AdminAuditLog.objects.create',
                   side_effect=RuntimeError('模拟写审计失败')):
            with self.assertRaisesMessage(RuntimeError, '模拟写审计失败'):
                writer.put(self.path, payload, format='json')
        with store_context(store):
            self.assertFalse(RecruitmentPosition.objects.filter(code='teamplay').exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id='recruitment-audit-retry').exists())
        retry = writer.put(self.path, payload, format='json')
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertEqual(retry.data['data']['version'], 1)
