from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from orders.models import Order
from orders.tests import test_provider_aftersale_status as fixture
from wallet.models import Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=True)
class EarlyCompletionRoundsTest(APITransactionTestCase):
    setUp = fixture.ProviderAfterSaleStatusTest.setUp
    login = fixture.ProviderAfterSaleStatusTest.login
    ok = fixture.ProviderAfterSaleStatusTest.ok

    def test_only_matching_current_parties_confirm_rounds_once(self):
        self.service.price = 200
        self.service.price_unit = '局'
        self.service.save(update_fields=['price', 'price_unit'])
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'game_rounds': 5, 'client_request_id': 'rounds-original-pay',
        }, format='json'))['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                 {'entry_image': fixture.image()}, format='multipart'))
        self.assertEqual(Order.objects.get(pk=order_id).price_unit_snapshot, '局')
        self.service.price_unit = '小时'
        self.service.save(update_fields=['price_unit'])
        path = f'/api/orders/orders/{order_id}/early-completion/rounds/'
        request = {'completed_rounds': 3, 'client_request_id': 'rounds-boss-1'}

        self.login(self.staff)
        self.assertEqual(self.client.post(path, request, format='json').status_code, 403)
        self.login(self.boss)
        offered = self.client.post(path, request, format='json')
        self.assertEqual(offered.status_code, 201, offered.data)
        self.assertEqual(offered.data['data']['state'], 'AWAITING_OTHER_PARTY')
        self.assertEqual(self.client.post(path, {**request, 'completed_rounds': 4}, format='json').status_code, 409)

        self.login(self.provider)
        disagreed = self.client.post(path, {'completed_rounds': 2, 'client_request_id': 'rounds-provider-1'}, format='json')
        self.assertEqual(disagreed.status_code, 201, disagreed.data)
        self.assertEqual(disagreed.data['data']['state'], 'DISAGREEMENT')
        agreed = self.client.post(path, {'completed_rounds': 3, 'client_request_id': 'rounds-provider-2'}, format='json')
        self.assertEqual(agreed.status_code, 201, agreed.data)
        state = agreed.data['data']
        self.assertEqual((state['state'], state['purchased_rounds'], state['agreed_rounds']), ('AGREED', 5, 3))
        self.assertEqual(state['provider_confirmation']['account_id'], self.accounts[self.provider.pk].pk)
        self.assertEqual(state['boss_confirmation']['account_id'], self.accounts[self.boss.pk].pk)
        self.assertEqual(self.client.get(path).data['data'], state)
        self.assertEqual(self.client.post(path, {'completed_rounds': 1, 'client_request_id': 'late-edit'},
                                          format='json').status_code, 409)

        self.login(self.boss)
        with override_settings(EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED=False):
            replay = self.client.post(path, request, format='json')
        self.assertEqual(replay.json(), offered.json())
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.status, order.amount), (Order.Status.IN_SERVICE, 1000))
        self.assertEqual(list(order.early_rounds_confirmations.order_by('pk').values_list('completed_rounds', flat=True)),
                         [3, 2, 3])
        self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [(Transaction.TxType.PAY, -1000)])
        self.assertEqual(Wallet.objects.get(account=self.accounts[self.boss.pk]).balance, 49000)
