from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, OtpCredential
from club_accounts.otp import encrypt_secret, hotp
from console.models import ContentComplianceReceipt
from stores.context import store_context
from stores.models import Store, StoreDomain

from .models import ProviderFeedDraft, ProviderFeedReviewRequest


DRAFTS = '/api/club/provider-feed/drafts/'
PASSWORD_LOGIN = '/api/users/password-login/'
HOST_A = 'provider-feed-a.test'
HOST_B = 'provider-feed-b.test'
TEST_PASSWORD = 'isolated-feed-test-password'
TEST_OTP_SECRET = 'JBSWY3DPEHPK3PXP'


@override_settings(ALLOWED_HOSTS=[HOST_A, HOST_B], LEGACY_FORCE_AUTH_COMPAT=False,
                   LOGIN_OTP_REQUIRED=True, WECHAT_MOCK_LOGIN=False)
class ProviderFeedDraftAPITests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.stores = {}
        cls.owners = {}
        for letter, host in (('a', HOST_A), ('b', HOST_B)):
            store = Store.objects.create(
                slug=f'provider-feed-{letter}', name=f'草稿隔离测试店 {letter}',
                database_alias=f'store_{letter}', status=Store.Status.ACTIVE,
            )
            StoreDomain.objects.create(store=store, hostname=host)
            cls.stores[host] = store
            cls.owners[host] = cls.create_identity(store, 7320, 'draft-owner', ClubAccount.AccountType.PROVIDER)
        cls.peer = cls.create_identity(cls.stores[HOST_A], 7321, 'draft-peer', ClubAccount.AccountType.PROVIDER)
        cls.boss = cls.create_identity(cls.stores[HOST_A], 7322, 'draft-boss', ClubAccount.AccountType.BOSS)

    @staticmethod
    def create_identity(store, account_id, username, role):
        with store_context(store):
            account = ClubAccount.objects.create_account(
                id=account_id, username=username, account_type=role, password=TEST_PASSWORD,
            )
            OtpCredential.objects.create(account=account, secret_ciphertext=encrypt_secret(TEST_OTP_SECRET))
            return account

    def setUp(self):
        self.login_at = timezone.now()

    def client_for(self, host, account=None):
        account = account or self.owners[host]
        client = APIClient(HTTP_HOST=host)
        credentials = {
            'audience': 'boss' if account.account_type == ClubAccount.AccountType.BOSS else 'provider',
            'username': account.username,
            'password': TEST_PASSWORD,
        }
        with patch('club_accounts.otp.timezone.now', return_value=self.login_at):
            response = client.post(PASSWORD_LOGIN, credentials, format='json')
            self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data.get('msg'))
            challenge = response.data['data']
            self.assertTrue(challenge['requiresOTP'])
            code = hotp(TEST_OTP_SECRET, int(self.login_at.timestamp()) // 30)
            response = client.post(PASSWORD_LOGIN, {
                **credentials, 'otpChallenge': challenge['otpChallenge'], 'otpCode': code,
            }, format='json')
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data.get('msg'))
        self.assertEqual(response.data['data']['userInfo']['id'], str(account.pk))
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + response.data['data']['token'])
        self.login_at += timedelta(seconds=30)
        return client

    def assert_private(self, response, status):
        self.assertEqual(response.status_code, status, getattr(response, 'data', None))
        self.assertIn('private', response['Cache-Control'])
        self.assertIn('no-store', response['Cache-Control'])
        return response.data

    def test_owner_submits_reads_retries_and_withdraws(self):
        client = self.client_for(HOST_A)
        payload = {'text': ' 只给本人看 🎮 ', 'client_request_id': 'draft-create-1'}
        receipt = self.assert_private(client.post(DRAFTS, payload, format='json'), 200)
        draft_id = receipt['data']['id']
        self.assertEqual(receipt, {'code': 0, 'data': {'id': draft_id}})
        url = f'{DRAFTS}{draft_id}/'
        with store_context(self.stores[HOST_A]):
            row = ProviderFeedDraft.objects.get(pk=draft_id)
        detail = self.assert_private(client.get(url), 200)
        self.assertEqual(detail, {'code': 0, 'data': {
            'id': draft_id, 'text': '只给本人看 🎮', 'submitted_at': row.submitted_at.isoformat(),
            'version': 1,
        }})
        replay = client.post(DRAFTS, {'text': detail['data']['text'], 'client_request_id': 'draft-create-1 '}, format='json')
        self.assertEqual(self.assert_private(replay, 200), receipt)
        changed = client.post(DRAFTS, {**payload, 'text': '改过的文字'}, format='json')
        self.assertEqual(self.assert_private(changed, 409)['code'], 409)

        withdrawal = self.assert_private(client.delete(url), 200)
        self.assertEqual(self.assert_private(client.delete(url), 200), withdrawal)
        self.assert_private(client.get(url), 404)
        self.assertEqual(self.assert_private(client.post(DRAFTS, payload, format='json'), 200), receipt)
        self.assert_private(client.get(url), 404)
        with store_context(self.stores[HOST_A]):
            saved = ProviderFeedDraft.objects.get()
        self.assertEqual(withdrawal, {'code': 0, 'data': {
            'id': draft_id, 'withdrawn_at': saved.withdrawn_at.isoformat(),
        }})
        self.assertEqual(saved.text, detail['data']['text'])

    def test_other_people_and_public_feeds_cannot_read_or_withdraw(self):
        owner = self.client_for(HOST_A)
        peer = self.client_for(HOST_A, self.peer)
        boss = self.client_for(HOST_A, self.boss)
        text = '本店本人的私有文字'
        payload = {'text': text, 'client_request_id': 'draft-owner-only'}
        created = self.assert_private(owner.post(DRAFTS, payload, format='json'), 200)
        url = f"{DRAFTS}{created['data']['id']}/"
        anonymous = APIClient(HTTP_HOST=HOST_A)
        self.assert_private(anonymous.get(url), 401)
        for method in (peer.get, peer.delete):
            self.assert_private(method(url), 404)
        for method in (boss.get, boss.delete):
            self.assert_private(method(url), 403)
        self.assert_private(boss.post(DRAFTS, payload, format='json'), 403)
        self.assert_private(owner.get(DRAFTS), 405)
        for forged in ({'author_id': self.peer.pk}, {'published': True}, {'store_slug': self.stores[HOST_B].slug}):
            self.assert_private(owner.post(DRAFTS, {**payload, **forged}, format='json'), 400)
        for response in (boss.get('/api/club/feed/'), anonymous.get('/api/club/content/')):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertNotIn(text, str(response.data))
        self.assertEqual(self.assert_private(owner.get(url), 200)['data']['text'], text)
        with store_context(self.stores[HOST_A]):
            self.assertEqual(ProviderFeedDraft.objects.count(), 1)

    def test_identical_ids_and_original_request_numbers_are_store_local(self):
        self.assertEqual(self.owners[HOST_A].pk, self.owners[HOST_B].pk)
        draft_id, request_id = 7410, 'same-local-draft'
        url = f'{DRAFTS}{draft_id}/'
        clients = {}
        for host, text in ((HOST_A, '甲店草稿'), (HOST_B, '乙店草稿')):
            with store_context(self.stores[host]):
                author = self.owners[host]
                ProviderFeedDraft.objects.create(id=draft_id, author=author, business_cycle=author.business_cycle,
                                                 text=text, client_request_id=request_id)
            client = clients[host] = self.client_for(host)
            self.assertEqual(self.assert_private(client.get(url), 200)['data']['text'], text)
            retry = self.assert_private(client.post(DRAFTS, {
                'text': text, 'client_request_id': request_id,
            }, format='json'), 200)
            self.assertEqual(retry['data']['id'], draft_id)

        first, second = clients[HOST_A], clients[HOST_B]
        self.assert_private(first.get(url, HTTP_HOST=HOST_B), 401)
        self.assert_private(first.delete(url, HTTP_HOST=HOST_B), 401)
        self.assert_private(first.post(DRAFTS, {'text': '外店', 'client_request_id': request_id},
                                       format='json', HTTP_HOST=HOST_B), 401)
        self.assertEqual(first.get(url, {'store': self.stores[HOST_B].slug}).status_code, 400)
        self.assertEqual(first.get(url, HTTP_X_STORE_SLUG=self.stores[HOST_B].slug).status_code, 400)
        self.assert_private(first.delete(url), 200)
        self.assert_private(first.get(url), 404)
        self.assertEqual(self.assert_private(second.get(url), 200)['data']['text'], '乙店草稿')

    def test_old_session_and_old_draft_are_unavailable_after_reentry(self):
        client = self.client_for(HOST_A)
        payload = {'text': '原周期草稿', 'client_request_id': 'previous-cycle'}
        first = self.assert_private(client.post(DRAFTS, payload, format='json'), 200)['data']['id']
        url = f'{DRAFTS}{first}/'
        actor = self.owners[HOST_A]
        with store_context(self.stores[HOST_A]):
            ClubAccount.objects.filter(pk=actor.pk).update(
                license_membership_active=False, business_cycle=actor.business_cycle + 1,
            )
        self.assert_private(client.get(url), 401)
        self.assert_private(client.delete(url), 401)
        self.assert_private(client.post(DRAFTS, payload, format='json'), 401)
        with store_context(self.stores[HOST_A]):
            ClubAccount.objects.filter(pk=actor.pk).update(
                license_membership_active=True, business_cycle=actor.business_cycle + 2,
            )
        rejoined = self.client_for(HOST_A)
        self.assert_private(client.get(url), 401)
        self.assert_private(rejoined.get(url), 404)
        self.assert_private(rejoined.delete(url), 404)
        self.assert_private(rejoined.post(DRAFTS, payload, format='json'), 409)
        new = self.assert_private(rejoined.post(DRAFTS, {
            'text': '新周期草稿', 'client_request_id': 'current-cycle',
        }, format='json'), 200)['data']['id']
        self.assertEqual(self.assert_private(rejoined.get(f'{DRAFTS}{new}/'), 200)['data']['text'], '新周期草稿')
        with store_context(self.stores[HOST_A]):
            self.assertEqual(ProviderFeedDraft.objects.count(), 2)
            self.assertIsNone(ProviderFeedDraft.objects.get(pk=first).withdrawn_at)

    def test_revoked_view_permission_blocks_all_draft_operations(self):
        owner = self.client_for(HOST_A)
        payload = {'text': '查看停用前草稿', 'client_request_id': 'view-disabled'}
        draft_id = self.assert_private(owner.post(DRAFTS, payload, format='json'), 200)['data']['id']
        url = f'{DRAFTS}{draft_id}/'
        reviews = url + 'review-requests/'
        review_payload = {'draft_version': 1, 'client_request_id': 'review-before-revocation'}
        review = self.assert_private(owner.post(reviews, review_payload, format='json'), 200)['data']
        with store_context(self.stores[HOST_A]):
            ClubAccount.objects.filter(pk=self.owners[HOST_A].pk).update(can_view=False)
        self.assertEqual(owner.get('/api/users/me/').status_code, 200)
        self.assert_private(owner.get(url), 403)
        self.assert_private(owner.delete(url), 403)
        self.assert_private(owner.post(DRAFTS, payload, format='json'), 403)
        self.assert_private(owner.get(f"{reviews}{review['id']}/"), 403)
        self.assert_private(owner.post(reviews, review_payload, format='json'), 403)
        with store_context(self.stores[HOST_A]):
            self.assertIsNone(ProviderFeedDraft.objects.get(pk=draft_id).withdrawn_at)

    def create_review_draft(self, client, text, key):
        response = client.post(DRAFTS, {'text': text, 'client_request_id': key}, format='json')
        draft_id = self.assert_private(response, 200)['data']['id']
        return f'{DRAFTS}{draft_id}/'

    def test_owner_requests_review_and_recovers_original_receipt(self):
        owner = self.client_for(HOST_A)
        text = '全网第一场训练 🎮'
        draft_url = self.create_review_draft(owner, text, 'review-source')
        draft = self.assert_private(owner.get(draft_url), 200)['data']
        url = draft_url + 'review-requests/'
        payload = {'draft_version': draft['version'], 'client_request_id': 'review-original'}
        receipt = self.assert_private(owner.post(url, payload, format='json'), 200)
        review_id = receipt['data']['id']
        with store_context(self.stores[HOST_A]):
            saved = ProviderFeedReviewRequest.objects.get(pk=review_id)
            self.assertEqual((saved.author_id, saved.submitted_text, saved.client_request_id),
                             (self.owners[HOST_A].pk, text, 'review-original'))
            self.assertFalse(ContentComplianceReceipt.objects.exists())
        self.assertEqual(receipt, {'code': 0, 'data': {
            'id': review_id, 'draft_id': draft['id'], 'draft_version': 1,
            'status': 'PENDING_REVIEW', 'submitted_at': saved.submitted_at.isoformat(),
        }})
        self.assertEqual(self.assert_private(owner.get(f'{url}{review_id}/'), 200), receipt)
        replay = owner.post(url, {**payload, 'client_request_id': ' review-original '}, format='json')
        self.assertEqual(self.assert_private(replay, 200), receipt)
        for invalid in ({**payload, 'draft_version': True}, {**payload, 'category': 'STORE_INTRODUCTION'}):
            self.assert_private(owner.post(url, invalid, format='json'), 400)
        other_draft = self.create_review_draft(owner, text, 'different-draft')
        self.assert_private(owner.post(other_draft + 'review-requests/', payload, format='json'), 409)
        with store_context(self.stores[HOST_A]):
            self.assertEqual(ProviderFeedReviewRequest.objects.count(), 1)

    def test_review_requests_are_private_to_the_author_and_store(self):
        draft_id = 7410
        url = f'{DRAFTS}{draft_id}/review-requests/'
        payload = {'draft_version': 1, 'client_request_id': 'same-review-request'}
        receipts = {}
        clients = {}
        for host, text in ((HOST_A, '甲店申请正文'), (HOST_B, '乙店申请正文')):
            with store_context(self.stores[host]):
                author = self.owners[host]
                ProviderFeedDraft.objects.create(id=draft_id, author=author, business_cycle=author.business_cycle,
                                                 text=text, client_request_id='same-draft')
            client = clients[host] = self.client_for(host)
            receipt = self.assert_private(client.post(url, payload, format='json'), 200)
            receipts[host] = receipt
            with store_context(self.stores[host]):
                saved = ProviderFeedReviewRequest.objects.get()
                self.assertEqual((saved.pk, saved.draft_id, saved.submitted_text),
                                 (receipt['data']['id'], draft_id, text))

        first = clients[HOST_A]
        detail = f"{url}{receipts[HOST_A]['data']['id']}/"
        peer = self.client_for(HOST_A, self.peer)
        boss = self.client_for(HOST_A, self.boss)
        self.assert_private(peer.post(url, payload, format='json'), 404)
        self.assert_private(peer.get(detail), 404)
        self.assert_private(boss.post(url, payload, format='json'), 403)
        self.assert_private(boss.get(detail), 403)
        self.assert_private(first.post(url, payload, format='json', HTTP_HOST=HOST_B), 401)
        self.assert_private(first.get(detail, HTTP_HOST=HOST_B), 401)
        for host, client in clients.items():
            receipt = receipts[host]
            self.assertEqual(self.assert_private(client.get(f"{url}{receipt['data']['id']}/"), 200), receipt)
            with store_context(self.stores[host]):
                self.assertEqual(ProviderFeedReviewRequest.objects.count(), 1)

    def test_old_version_cannot_reuse_review_evidence(self):
        owner = self.client_for(HOST_A)
        draft_url = self.create_review_draft(owner, '旧版正文', 'versioned-source')
        draft = self.assert_private(owner.get(draft_url), 200)['data']
        url = draft_url + 'review-requests/'
        payload = {'draft_version': draft['version'], 'client_request_id': 'review-version-one'}
        first = self.assert_private(owner.post(url, payload, format='json'), 200)['data']

        # Model the saved version a future draft editor would leave behind.
        with store_context(self.stores[HOST_A]):
            ProviderFeedDraft.objects.filter(pk=draft['id']).update(version=2, text='新版正文')
        current = self.assert_private(owner.get(draft_url), 200)['data']
        self.assertEqual((current['version'], current['text']), (2, '新版正文'))
        self.assert_private(owner.get(f"{url}{first['id']}/"), 404)
        self.assert_private(owner.post(url, payload, format='json'), 409)
        self.assert_private(owner.post(url, {**payload, 'draft_version': current['version']}, format='json'), 409)
        second = self.assert_private(owner.post(url, {
            'draft_version': current['version'], 'client_request_id': 'review-version-two',
        }, format='json'), 200)['data']
        self.assertNotEqual(first['id'], second['id'])
        with store_context(self.stores[HOST_A]):
            saved = dict(ProviderFeedReviewRequest.objects.values_list('draft_version', 'submitted_text'))
            ProviderFeedDraft.objects.filter(pk=draft['id']).update(version=3, text='旧版正文')
        self.assertEqual(saved, {1: '旧版正文', 2: '新版正文'})
        self.assert_private(owner.get(f"{url}{first['id']}/"), 404)
        self.assert_private(owner.post(url, {**payload, 'draft_version': 3}, format='json'), 409)

    def test_withdrawal_hides_review_from_read_and_original_request_replay(self):
        owner = self.client_for(HOST_A)
        draft_url = self.create_review_draft(owner, '撤回前申请正文', 'withdraw-review-source')
        url = draft_url + 'review-requests/'
        payload = {'draft_version': 1, 'client_request_id': 'withdrawn-review'}
        receipt = self.assert_private(owner.post(url, payload, format='json'), 200)['data']
        self.assert_private(owner.delete(draft_url), 200)
        self.assert_private(owner.get(f"{url}{receipt['id']}/"), 404)
        self.assert_private(owner.post(url, payload, format='json'), 404)
        self.assert_private(owner.post(url, {**payload, 'client_request_id': 'second-review'}, format='json'), 404)
        with store_context(self.stores[HOST_A]):
            kept = ProviderFeedReviewRequest.objects.get()
        self.assertEqual((kept.pk, kept.submitted_text), (receipt['id'], '撤回前申请正文'))
