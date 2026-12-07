"""A signed offline license remains readable but cannot authorize a renewal."""
from unittest import skipUnless

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.tokens import issue_account_tokens
from stores.context import resolve_store, store_context
from stores.license_codes import issue
from stores.models import PlatformAccount, PlatformRoleGrant, Store, StoreLicenseActivationAudit
from stores.platform_auth import issue_tokens
from stores.tests_foundation import admin


@skipUnless(settings.ISOLATED_CONTROL_PLANE and
            {'store_a', 'store_b'}.issubset(settings.DATABASES), 'requires isolated three-database settings')
@override_settings(LICENSE_SNAPSHOT_CACHE_ENABLED=True, LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
                   PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class StoreLicenseRenewalOfflineTests(TransactionTestCase):
    databases = ({'default', 'store_a', 'store_b'} if {'store_a', 'store_b'}.issubset(settings.DATABASES)
                 else {'default'})

    def test_cached_status_cannot_activate_a_pending_renewal_until_control_recovers(self):
        store = Store.objects.create(slug='xinan', name='兴安电竞', currency_name='星辉',
            database_alias='store_b', status='ACTIVE', initialized_at=timezone.now())
        platform = PlatformAccount.objects.create(username='license-renewal-issuer',
                                                  phone='13800001123', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=platform, role='SUPER_ADMIN', scope_slug='*')
        issuer, _ = issue_tokens(platform, 'SMS', platform.phone)
        with store_context(store):
            owner = admin('license-renewal-admin', super_admin=True)
            owner.is_phone_verified = True
            owner.save(update_fields=['is_phone_verified'])
            token, _ = issue_account_tokens(owner, auth_method='password_sms')
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        path = '/api/admin/license/activate'
        resolve_store('xinan')
        initial, initial_code = issue(AccessToken(issuer), store_slug=store.slug, tier='PRO',
                                      kind='INITIAL', amount_due_fen=0)
        activated = client.post(path, {'license_code': initial_code}, format='json')
        self.assertEqual(activated.status_code, 200)
        pending, renewal_code = issue(AccessToken(issuer), store_slug=store.slug, tier='PRO',
                                      kind='RENEW', amount_due_fen=0)
        self.assertEqual(pending.starts_at, initial.ends_at)

        def fail_control_sql(_execute, _sql, _params, _many, _context):
            raise DatabaseError('simulated control outage')

        with connections['default'].execute_wrapper(fail_control_sql):
            cached = client.get(path)
            self.assertEqual(cached.status_code, 200, cached.data)
            self.assertEqual(cached.data['data']['license_source'], 'CACHE')
            self.assertFalse(cached.data['data']['activation_service_available'])
            refused = client.post(path, {'license_code': renewal_code}, format='json')
            self.assertEqual(refused.status_code, 503)
            self.assertEqual(refused['Cache-Control'], 'no-store')
            self.assertNotContains(refused, renewal_code, status_code=503)

        pending.refresh_from_db()
        self.assertIsNone(pending.activated_at)
        self.assertEqual(StoreLicenseActivationAudit.objects.count(), 1)
        recovered = client.post(path, {'license_code': renewal_code}, format='json')
        self.assertEqual(recovered.status_code, 200)
        self.assertTrue(recovered.data['data']['newly_activated'])
        replay = client.post(path, {'license_code': renewal_code}, format='json')
        self.assertEqual(replay.status_code, 200)
        self.assertFalse(replay.data['data']['newly_activated'])
        self.assertEqual(StoreLicenseActivationAudit.objects.filter(license_code=pending).count(), 1)
