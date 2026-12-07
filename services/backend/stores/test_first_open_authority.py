"""A configuring store opens only with current platform-wide authority."""
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from stores.models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store, StoreRoutingRevision
from stores.platform_auth import issue_tokens
from stores.platform_store_setup import PlatformOpeningReadinessView


@override_settings(PLATFORM_IDENTITY_ENABLED=True, STORE_FIRST_OPEN_ENABLED=True, ALLOWED_HOSTS=['*'],
                   STORE_HOST_BINDINGS={'xa.esports.club': 'xinan'})
class FirstOpenAuthorityTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'}

    def test_platform_grant_revoked_after_precheck_cannot_open_store(self):
        Store.objects.filter(slug='shenglang').update(database_alias='store_a')
        # The local-preview directory entry is the provisioning lock anchor.
        Store.objects.update_or_create(slug='local-preview', defaults={
            'name': '本地预览', 'database_alias': 'default', 'status': Store.Status.ACTIVE,
        })
        target = Store.objects.create(slug='xinan', name='兴安测试门店', entity_prefix='XA',
            provider_name_prefix='XA', currency_name='星辉', database_alias='store_b',
            status=Store.Status.CONFIGURING, initialized_at=timezone.now())
        admin = PlatformAccount.objects.create(username='opening-authority-owner',
            phone='13800001813', is_phone_verified=True)
        grant = PlatformRoleGrant.objects.create(account=admin, role='SUPER_ADMIN', scope_slug='*')
        # Keep a valid platform identity after revocation, but without opening authority.
        PlatformRoleGrant.objects.create(account=admin, role='FINANCE', scope_slug='*')
        token, _ = issue_tokens(admin, 'SMS', admin.phone)
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        path = f'/api/admin/platform/store-management/{target.pk}/setup/readiness'
        allowed = PlatformOpeningReadinessView.allowed

        def revoke_after_precheck(view, request):
            current = allowed(view, request)
            self.assertTrue(current)
            PlatformRoleGrant.objects.filter(pk=grant.pk).update(is_active=False)
            return current

        with (patch.object(PlatformOpeningReadinessView, 'allowed', revoke_after_precheck),
              patch('stores.opening_readiness.opening_readiness') as readiness):
            refused = client.post(path, {'confirm': True}, format='json')
        self.assertEqual(refused.status_code, 403, refused.data)
        readiness.assert_not_called()
        target.refresh_from_db()
        self.assertEqual(target.status, Store.Status.CONFIGURING)
        self.assertFalse(PlatformAuditEvent.objects.filter(action='store.first_opened',
                                                           target_store_slug=target.slug).exists())
        self.assertFalse(StoreRoutingRevision.objects.filter(store=target).exists())

        PlatformRoleGrant.objects.filter(pk=grant.pk).update(is_active=True)
        blocked = client.post(path, {'confirm': True}, format='json')
        self.assertEqual(blocked.status_code, 409, blocked.data)
        self.assertEqual(blocked.data['errorCode'], 'STORE_OPENING_BLOCKED')
        self.assertFalse(blocked.data['data']['can_open'])
        target.refresh_from_db()
        self.assertEqual(target.status, Store.Status.CONFIGURING)
