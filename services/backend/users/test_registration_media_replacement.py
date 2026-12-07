from io import BytesIO
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from django.test import override_settings
from PIL import Image
from rest_framework.test import APITestCase

from club_accounts.tokens import issue_account_tokens
from stores.context import resolve_store, store_context
from users import test_provider_registration as fixtures


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'], LEGACY_FORCE_AUTH_COMPAT=False)
class RegistrationMediaReplacementTests(APITestCase):
    url = fixtures.ProviderRegistrationTests.url
    picture = fixtures.ProviderRegistrationTests.picture
    identity = fixtures.ProviderRegistrationTests.identity
    payload = fixtures.ProviderRegistrationTests.payload
    submit = fixtures.ProviderRegistrationTests.submit
    authenticate_admin = fixtures.ProviderRegistrationTests.authenticate_admin

    def assert_photo(self, path, color):
        result = self.client.get(path)
        self.assertEqual(result.status_code, 200)
        with Image.open(BytesIO(b''.join(result.streaming_content))) as photo:
            self.assertEqual(photo.getpixel((0, 0)), color)

    def test_replacing_document_invalidates_old_ticket_even_before_old_file_cleanup(self):
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            self.check_synthetic_replacement()

    def check_synthetic_replacement(self):
        row = self.submit()
        store = resolve_store()
        reviewer = self.authenticate_admin()
        detail_path = f'/api/admin/provider-registrations/{row.pk}/'
        receipt = self.client.get(detail_path)
        self.assertEqual(receipt.status_code, 200, receipt.data)
        old_link = urlsplit(receipt.data['data']['id_front_url']).path
        old_ticket = old_link.rstrip('/').rsplit('/', 1)[-1]
        self.assert_photo(old_link, (162, 181, 204))
        self.assertEqual(self.client.post(detail_path + 'reject/', {
            'revision': 1, 'review_note': '请重新上传清晰的测试图片',
        }, format='json').data['code'], 0)

        self.client.credentials()
        storage, old_file = row.id_front.storage, row.id_front.name
        with store_context(store), self.captureOnCommitCallbacks(execute=True) as callbacks:
            replacement = self.client.post(self.url + 'resubmit/', self.payload(
                id_front=self.picture('replacement.png', '#ff2277'),
            ), format='multipart')
            self.assertEqual(replacement.status_code, 200, replacement.data)
            self.assertEqual(replacement.data['data']['revision'], 2)
            self.assertTrue(storage.exists(old_file))
            self.assertEqual(self.client.get(old_link).status_code, 404)
        self.assertTrue(callbacks)
        with store_context(store):
            self.assertFalse(storage.exists(old_file))
            self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(reviewer)[0])

        renewed = self.client.post('/api/media/renew/', {'ticket': old_ticket}, format='json')
        self.assertEqual(renewed.status_code, 404)
        updated = self.client.get(detail_path).data['data']
        self.assertEqual(updated['revision'], 2)
        new_link = urlsplit(updated['id_front_url']).path
        self.assertNotEqual(new_link, old_link)
        self.assert_photo(new_link, (255, 34, 119))
