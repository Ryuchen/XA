from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens


@override_settings(ALLOWED_HOSTS=['sl.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
class StoreFollowOwnerTests(TestCase):
    def test_boss_sees_own_follow_and_store_count_but_not_other_boss_identity(self):
        url = '/api/club/store-follow/'
        clients = []
        for username in ('follow-owner', 'follow-observer'):
            account = ClubAccount.objects.create_account(
                username=username, nickname=username, account_type='BOSS',
            )
            clients.append(APIClient(
                HTTP_HOST='sl.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0],
            ))
        owner, observer = clients

        followed = owner.put(url, {'following': True, 'client_request_id': 'owner-follow'}, format='json')
        self.assertEqual(followed.status_code, 200, followed.data)
        self.assertEqual(followed.data['data'], {'following': True, 'followers_count': 1})
        for client, following in ((owner, True), (observer, False)):
            response = client.get(url)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response['Cache-Control'], 'no-store')
            self.assertEqual(response.data['data'], {'following': following, 'followers_count': 1})
        self.assertEqual(observer.get('/api/admin/store-followers/').status_code, 403)
