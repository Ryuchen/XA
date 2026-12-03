"""Read existing store purchase applications through the platform module API."""

from unittest.mock import patch

from rest_framework.test import APIClient

from stores.models import (
    PlatformAccount, PlatformRoleGrant, StoreH5Authorization, StoreH5Contract,
    StoreH5ContractRequest, StoreH5PaymentReceipt,
)
from stores.platform_auth import issue_tokens

from .test_h5_branding import H5ModulesAPITestCase, MODULES


class PlatformH5PurchaseIntentTests(H5ModulesAPITestCase):
    def register_intent(self, staff, key, note):
        version = self.ok(staff.get(MODULES))['version']
        response = staff.post(MODULES + 'requests/', {
            'client_request_id': key, 'expected_version': version, 'kind': 'PURCHASE', 'note': note,
        }, format='json')
        saved, = self.ok(response)['requests']
        self.assertEqual((saved['client_request_id'], saved['kind'], saved['status'], saved['note']),
                         (key, 'PURCHASE', 'SUBMITTED', note))
        return saved

    def contract_facts(self):
        models = StoreH5Contract, StoreH5ContractRequest, StoreH5PaymentReceipt, StoreH5Authorization
        return [list(model.objects.order_by('pk').values()) for model in models]

    def test_super_admin_reads_only_the_requested_stores_intent(self):
        key = 'qa-platform-purchase-intent'
        first = self.register_intent(self.staff, key, '声浪年度购买意向')
        other_staff = self.staff_client(self.second)
        second = self.register_intent(other_staff, key, '兴安年度购买意向')
        self.assertNotEqual(first['id'], second['id'])

        for store, saved in ((self.first, first), (self.second, second)):
            with self.subTest(store=store.slug):
                path = self.platform_path(store)
                response = self.platform.get(path)
                module = self.ok(response)
                self.assertEqual(response['Cache-Control'], 'no-store')
                self.assertEqual((module['store_slug'], module['requests']), (store.slug, [saved]))
                self.assertEqual((module['h5']['status'], module['h5']['can_create_order']), ('NOT_PURCHASED', False))
                self.assertEqual(module['allowed_actions'], [])
                self.assertEqual(self.ok(self.platform.get(f'{path}/receipts/{key}'))['status'], 'NOT_FOUND')

        self.assertEqual(self.receipt(self.staff, key)['result'], first)
        self.assertEqual(self.receipt(other_staff, key)['result'], second)
        self.assertEqual(self.contract_facts(), [[], [], [], []])

    def test_platform_order_and_finance_roles_cannot_read_intents(self):
        self.register_intent(self.staff, 'qa-platform-purchase-denied', '本店意向备注')
        for index, (role, scope) in enumerate((('ORDER_VIEWER', self.first.slug),
                                               ('ORDER_OPERATOR', self.first.slug), ('FINANCE', '*')), start=1):
            with self.subTest(role=role):
                actor = PlatformAccount.objects.create(
                    username=f'qa-h5-intent-{role.lower()}', phone=f'1380000835{index}', is_phone_verified=True,
                )
                PlatformRoleGrant.objects.create(account=actor, role=role, scope_slug=scope)
                token = issue_tokens(actor, 'SMS', actor.phone)[0]
                client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
                response = client.get(self.platform_path(self.first))
                self.assertEqual((response.status_code, response.data['errorCode']), (403, 'PLATFORM_FORBIDDEN'))
                self.assertNotIn('data', response.data)

        self.assertEqual(self.staff.get(self.platform_path(self.first)).status_code, 401)

    def test_active_contract_expiry_preserves_intent_and_contract_facts(self):
        self.open(self.first, 'platform-purchase-expiry')
        saved = self.register_intent(self.staff, 'qa-platform-purchase-expiry', '到期后续购意向')
        facts = self.contract_facts()
        path = self.platform_path(self.first)

        active = self.ok(self.platform.get(path))
        self.assertEqual((active['h5']['status'], active['h5']['can_create_order']), ('ACTIVE', True))
        self.assertEqual(active['requests'], [saved])
        with patch('django.utils.timezone.now', return_value=self.end):
            expired = self.ok(self.platform.get(path))
        self.assertEqual((expired['h5']['status'], expired['h5']['can_create_order']), ('EXPIRED', False))
        self.assertEqual(expired['requests'], [saved])
        self.assertEqual(self.contract_facts(), facts)
