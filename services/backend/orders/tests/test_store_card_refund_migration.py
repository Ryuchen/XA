from contextlib import contextmanager

from django.db import IntegrityError, connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from . import test_negotiation_termination as agreement_fixture


class StoreCardRefundMigrationTest(TransactionTestCase):
    account = agreement_fixture.NegotiationTerminationTests.account
    client_for = agreement_fixture.NegotiationTerminationTests.client_for
    case = agreement_fixture.NegotiationTerminationTests.case
    propose = agreement_fixture.NegotiationTerminationTests.propose
    accepted = agreement_fixture.NegotiationTerminationTests.accepted

    @contextmanager
    def old_execution_schema(self):
        name = connection.settings_dict['NAME']
        if connection.vendor != 'sqlite' or not (name == ':memory:' or 'mode=memory' in name):
            self.skipTest('This test rewinds one migration on the disposable SQLite schema')
        old = [('orders', '0349_transferred_hourly_seat_confirmation'), ('wallet', '0106_store_card_order_return')]
        target = ('orders', '0350_store_card_negotiation_execution')
        with override_settings(MIGRATION_MODULES={}):
            loader = MigrationLoader(None)
        old_state = loader.project_state(old)
        migration = loader.graph.nodes[target]
        with connection.schema_editor() as editor:
            migration.unapply(old_state.clone(), editor)
        try:
            yield old_state.apps
        finally:
            with connection.schema_editor() as editor:
                migration.apply(old_state.clone(), editor)

    def test_existing_wallet_and_zero_receipts_survive_card_link_migration(self):
        from django.apps import apps

        with self.old_execution_schema() as historical_apps:
            existing = self.seed_old_receipts(historical_apps)
        receipts = apps.get_model('orders', 'NegotiationExecution')
        self.assertEqual(receipts.objects.count(), 2)
        for pk, historical in existing.items():
            self.assertEqual(receipts.objects.values().get(pk=pk), historical | {'store_card_return_id': None})
            with self.assertRaises(IntegrityError), transaction.atomic():
                receipts.objects.filter(pk=pk).update(customer_transaction=None, zero_request_id=None)

    def test_0349_reads_original_wallet_and_completed_aftersale(self):
        self.assert_0349_receipt(1000)

    def test_0349_reads_original_zero_and_completed_aftersale(self):
        self.assert_0349_receipt(0)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       NEGOTIATION_ZERO_EXECUTION_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                       KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
    def assert_0349_receipt(self, amount):
        agreement_fixture.NegotiationTerminationTests.setUp(self)
        providers = sorted([self.a_account.pk, self.b_account.pk])
        case, proposal = self.accepted(amount=amount, scope=providers)
        request = {'proposal_id': proposal.pk, 'client_request_id': f'old-execution-{amount}'}
        staff = self.client_for(self.operator_account)
        url = f'/api/admin/aftersales/{case.pk}/negotiation-execution/'
        posted = staff.post(url, request, format='json')
        self.assertEqual(posted.status_code, 200, posted.data)

        with self.old_execution_schema():
            for enabled in (False, True):
                with self.subTest(enabled=enabled), override_settings(NEGOTIATION_REFUND_EXECUTION_ENABLED=enabled):
                    result = staff.get(url, request)
                    self.assertEqual(result.status_code, 200, result.data)
                    self.assertEqual(result.data['data'], posted.data['data'])
            aftersale = self.client_for(self.boss_account).get(f'/api/orders/orders/{self.order.pk}/aftersale/')
            self.assertEqual(aftersale.status_code, 200, aftersale.data)
            self.assertEqual(aftersale.data['data']['id'], case.pk)
            self.assertEqual(aftersale.data['data']['confirmed_termination_provider_ids'], providers)

    def seed_old_receipts(self, apps):
        user = apps.get_model('users', 'CustomUser').objects.create(username='card-migration-user')
        account = apps.get_model('club_accounts', 'ClubAccount').objects.create(
            username='card-migration-account', account_no='card-migration-account', account_type='BOSS')
        wallet = apps.get_model('wallet', 'Wallet').objects.create(account_id=account.pk, balance=20)
        service = apps.get_model('orders', 'ServiceItem').objects.create(name='card-migration-service', price=100)
        now = timezone.now()
        old_receipts = apps.get_model('orders', 'NegotiationExecution')
        existing = {}
        for refund_units in (20, 0):
            order = apps.get_model('orders', 'Order').objects.create(order_no=f'card-migration-{refund_units}',
                customer_id=user.pk, customer_account_id=account.pk, service_id=service.pk, amount=100)
            case = apps.get_model('orders', 'AfterSale').objects.create(order_id=order.pk, account_id=account.pk)
            proposal = apps.get_model('orders', 'NegotiationProposal').objects.create(case_id=case.pk,
                case_opened_at=case.created_at, case_request_id='original-case', version=1, request_id='proposal',
                created_by_id=account.pk, affected_accounts=[], refund_units=refund_units, provider_terms=[],
                explanation='migration fixture', terms_hash='a'*64, status='ACCEPTED', accepted_at=now)
            if refund_units:
                refund = apps.get_model('orders', 'OrderRefund').objects.create(
                    order_id=order.pk, amount=refund_units, operator_account_id=account.pk)
                credit = apps.get_model('wallet', 'Transaction').objects.create(wallet_id=wallet.pk,
                    order_id=order.pk, tx_type='REFUND', amount=refund_units, balance_after=refund_units)
                fields = {'refund_id': refund.pk, 'customer_transaction_id': credit.pk}
            else:
                fields = {'zero_order_id': order.pk, 'zero_request_id': 'original-zero'}
            receipt = old_receipts.objects.create(proposal_id=proposal.pk, operator_id=account.pk,
                terms_hash=proposal.terms_hash, allocation_hash='b'*64, accepted_at=now, **fields)
            existing[receipt.pk] = old_receipts.objects.values().get(pk=receipt.pk)

        return existing
