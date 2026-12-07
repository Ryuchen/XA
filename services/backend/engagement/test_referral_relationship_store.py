from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store


@override_settings(ALLOWED_HOSTS=['admin.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
class ReferralRelationshipStoreTests(TestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def staff(perms):
        user = make_console_user(perms)
        operator = get_or_create_account_for_legacy_user(user)
        user.admin_membership.account = operator
        user.admin_membership.save(update_fields=['account'])
        return APIClient(HTTP_HOST='admin.esports.club',
            HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(operator)[0])

    def test_staff_referral_updates_resolve_inviter_only_in_the_current_store(self):
        first, second = resolve_store(), xinan_store()
        with store_context(first):
            first_staff = self.staff(['user:view', 'user:edit'])
            first_target = ClubAccount.objects.create_account(
                id=6100, username='same-referral-target', account_type='BOSS',
            )
            first_referrer = ClubAccount.objects.create_account(
                id=6101, username='first-referrer', nickname='声浪推荐人', account_type='BOSS',
            )
        with store_context(second):
            second_staff = self.staff(['user:view', 'user:edit'])
            second_viewer = self.staff(['user:view'])
            second_target = ClubAccount.objects.create_account(
                id=6100, username='same-referral-target', account_type='BOSS',
            )
        self.assertEqual(first_target.pk, second_target.pk)
        path = f'/api/admin/users/{first_target.pk}/'
        payload = {'inviter': first_referrer.pk, 'inviter_commission_rate': 15}

        response = first_staff.patch(path, payload, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        self.assertEqual(response.data['data']['inviter_name'], '声浪推荐人')
        missing = second_staff.patch(path, payload, format='json')
        self.assertEqual(missing.status_code, 400, missing.data)
        with store_context(second):
            second_target.refresh_from_db()
            self.assertEqual((second_target.inviter_id, second_target.inviter_commission_rate), (None, 0))
            ClubAccount.objects.create_account(
                id=first_referrer.pk, username='second-referrer', nickname='兴安推荐人', account_type='BOSS',
            )

        self.assertEqual(second_viewer.patch(path, payload, format='json').status_code, 403)
        after_denial = second_viewer.get(path).data['data']
        self.assertIsNone(after_denial['inviter'])
        self.assertEqual(after_denial['inviter_commission_rate'], 0)
        second_response = second_staff.patch(path, {**payload, 'inviter_commission_rate': 8}, format='json')
        self.assertEqual(second_response.data['code'], 0, second_response.data)
        self.assertEqual(second_response.data['data']['inviter_name'], '兴安推荐人')
        self.assertEqual(second_response.data['data']['inviter_commission_rate'], 8)
        first_profile = first_staff.get(path).data['data']
        self.assertEqual((first_profile['inviter_name'], first_profile['inviter_commission_rate']), ('声浪推荐人', 15))
