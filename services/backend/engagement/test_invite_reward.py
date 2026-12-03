from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier, Event
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from club_accounts.services import get_or_create_account_for_legacy_user
from console.test_invite_attribution_lookup import LookupFixture
from console.invite_referral_binding import AUDIT_RESOURCE
from console.models import AdminAuditLog
from console.test_invite_referral_binding import ADMIN_HOST, FIRST_HOST, SECOND_HOST, _client, _staff, _store
from orders.models import Order
from orders.tests.factories import make_provider, make_service
from orders.tests.test_direct_payment_fee_contract import FeeFixture
from orders.tests.test_release_flow import screenshot
from stores.context import store_context
from support.models import SupportContactCard
from wallet.models import IdempotencyKey, ProviderReport, SystemConfig, Transaction
from wallet.services import claim_idempotency_key, get_wallet

from .confirmation import aftersale_deadline, process_order
from .invite_reward import PAYMENT_CUTOFF, POINT_KIND, InviteRewardConflict, _payment_candidates, award_invite_reward
from .models import InviteRewardReceipt, InviteRewardRuleVersion, MemberProfile, PointFundingLot, PointLedger, RetirementAudit
from .tasks import award_invite_rewards


RULE_URL = '/api/admin/club-config/invite-reward/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys(),
            'Requires two isolated store databases')
@override_settings(
    ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST, SECOND_HOST],
    LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
    REQUIRE_ORDER_EVIDENCE_IMAGES=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
)
class InviteRewardTests(LookupFixture, TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}
    reset_sequences = True

    def result(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def invite(self, slug='shenglang', alias='store_a', host=FIRST_HOST, *, with_balance=True):
        store = _store(slug, alias)
        operator, _, _, buyer, inviter, _, reference = self.bind(store, host)
        with store_context(store):
            if with_balance:
                self.seed_principal(buyer)
            buyer_client = _client(buyer, host)
            editor, _, editor_role = _staff('engagement:view', 'engagement:edit')
            finance, staff, _ = _staff('order:view', 'order:refund', 'support:edit')
            contact = SupportContactCard.objects.create(name='隔离经办', staff_account=staff,
                wecom_corp_id='wwtest', wecom_service_url='https://work.weixin.qq.com/kfid/kf-test')
            service = make_service(price=1000, commission_rate=20)
        return SimpleNamespace(store=store, host=host, buyer=buyer_client, buyer_account=buyer,
                               inviter=inviter, editor=editor, editor_role=editor_role, operator=operator,
                               finance=finance, service=service, contact=contact, reference_id=reference['reference_id'])

    def seed_principal(self, buyer):
        legacy = get_user_model().objects.get(username=buyer.username)
        wallet = get_wallet(user=legacy, account=buyer)
        wallet.balance = 4000
        wallet.save(update_fields=['balance'])
        PointFundingLot.objects.create(account=buyer, source_key='qa-opening-principal', kind='PREPAID', remaining=4000)

    def configure(self, sample, expected=0, minimum=9000, points=250, key='config-one'):
        return self.result(sample.editor.put(RULE_URL, {
            'expected_version': expected, 'minimum_net_coin_hundredths': minimum,
            'reward_point_hundredths': points, 'client_request_id': key,
        }, format='json'))['version']

    def pay(self, sample, key, *, service=None):
        with store_context(sample.store):
            legacy_provider = make_provider(deposit_mode='CASH', deposit_paid=40000)
            provider = get_or_create_account_for_legacy_user(legacy_provider)
            profile = legacy_provider.escort_profile
            profile.account = provider
            profile.save(update_fields=['account'])
            player = _client(provider, sample.host)
        created = self.result(sample.buyer.post('/api/orders/create/', {
            'service_id': (service or sample.service).pk, 'provider_id': provider.pk, 'support_contact_id': sample.contact.pk,
            'client_request_id': key,
        }, format='json'))
        with store_context(sample.store):
            order = Order.objects.get(pk=created['id'])
            self.assertEqual(order.inviter_account_id, sample.inviter.pk)
            self.assertEqual(order.inviter_commission_rate_snapshot, 0)
            payment = order.transactions.get(tx_type='PAY', status='SUCCESS')
        return SimpleNamespace(id=order.pk, payment=payment, provider=provider, player=player)

    def complete(self, sample, paid):
        self.start(paid)
        self.result(paid.player.post(f'/api/orders/orders/{paid.id}/complete/',
                                    {'completion_image': screenshot()}, format='multipart'))
        return self.ready_at(sample, paid)

    def start(self, paid):
        self.result(paid.player.post(f'/api/orders/orders/{paid.id}/start/',
                                    {'entry_image': screenshot()}, format='multipart'))

    def ready_at(self, sample, paid):
        with store_context(sample.store):
            order = Order.objects.get(pk=paid.id)
            self.assertEqual(order.status, Order.Status.COMPLETED)
            return aftersale_deadline(order) + timedelta(seconds=1)

    def full_refund(self, sample, paid, key):
        url = f'/api/admin/orders/{paid.id}/'
        preview = self.result(sample.finance.get(url + 'refund-preview/'))
        return self.result(sample.finance.post(url + 'refund/', {
            'reason': '隔离退款凭证核对', 'client_request_id': key, 'plan_token': preview['plan_token'],
        }, format='json'))

    def partial_refund(self, sample, paid, *, refund_units=300, retained_units=500):
        self.start(paid)
        case = self.result(sample.finance.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': paid.id, 'affected_provider_account_ids': [paid.provider.pk],
            'reason': '隔离协商部分退款', 'client_request_id': 'part-case',
        }, format='json'))
        case_url = f"/api/admin/aftersales/{case['id']}/"
        proposal = self.result(sample.finance.post(case_url + 'negotiation-proposal/', {
            'request_id': 'part-proposal', 'expected_version': 0, 'refund_units': refund_units,
            'provider_terms': [{'account_id': paid.provider.pk, 'retained_units': retained_units}],
            'explanation': '按双方确认的金额退款',
        }, format='json'))
        for client in (sample.buyer, paid.player):
            self.result(client.post(f'/api/orders/orders/{paid.id}/negotiation-proposal/', {
                'proposal_id': proposal['id'], 'accepted': True,
            }, format='json'))
        self.result(sample.finance.post(case_url + 'negotiation-execution/', {
            'proposal_id': proposal['id'], 'client_request_id': 'partial-refund',
        }, format='json'))
        return self.ready_at(sample, paid)

    def test_waits_for_first_then_uses_second_payments_version_after_full_refund(self):
        sample = self.invite()
        self.assertEqual(self.result(sample.editor.get(RULE_URL))['version'], 0)
        first_version = self.configure(sample)
        first = self.pay(sample, 'first-order')
        second_version = self.configure(sample, first_version, points=500, key='config-two')
        second = self.pay(sample, 'second-order')
        self.configure(sample, second_version, minimum=11000, points=750, key='config-three')
        due = self.complete(sample, second)
        request_id = f'auto:invite-reward:{sample.reference_id}'

        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            waiting = award_invite_reward(sample.reference_id, request_id)
            self.assertEqual((waiting.state, waiting.order_id), ('WAITING', first.id))
            with transaction.atomic(using=sample.store.database_alias):
                Transaction.objects.filter(pk=first.payment.pk).update(status='PENDING')
                missing = award_invite_reward(sample.reference_id, request_id)
                self.assertEqual((missing.state, missing.order_id), ('REVIEW', first.id))
                transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

        self.full_refund(sample, first, 'cancel-first')
        with store_context(sample.store), transaction.atomic(using=sample.store.database_alias):
            self.assertTrue(claim_idempotency_key(
                account=sample.inviter, request_id=f'invite-reward:{sample.reference_id}', scope='order.create',
            ))
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(award_invite_rewards(), 1)
            self.assertEqual(award_invite_rewards(), 0)
            replay = award_invite_reward(sample.reference_id, request_id)
            self.assertEqual((replay.state, replay.order_id, replay.receipt.rule_id), ('REPLAYED', second.id, second_version))
            self.assertEqual((replay.receipt.ledger.amount, replay.receipt.request.request_id), (500, request_id))
            self.assertEqual(replay.receipt.paid_coin_hundredths, 10000)
            refund = Order.objects.get(pk=first.id).refund_records.get()
            self.assertEqual(replay.receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': first_version,
                'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 10000,
                'refund_ids': [refund.pk], 'reason': 'FULLY_REFUNDED_CANCELLATION',
            }])
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 500)
            with self.assertRaises(InviteRewardConflict):
                award_invite_reward(sample.reference_id, 'different-request')
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_paid_first_offer_waits_and_wins_under_its_original_rule(self):
        sample = self.invite()
        original = self.configure(sample, minimum=10000)
        with store_context(sample.store):
            offer = make_service(experience_kind='NEW_FIRST', service_type='EXPERIENCE', platform='PC', price=1000)
        first = self.pay(sample, 'first-offer', service=offer)
        # A later publication can have exactly the debit's wall-clock timestamp.
        with patch('django.utils.timezone.now', return_value=first.payment.created_at):
            self.configure(sample, original, minimum=1000, points=500, key='later-rule')
        later = self.pay(sample, 'ordinary-after-offer')
        due = self.complete(sample, later)
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(award_invite_rewards(), 0)
            waiting = award_invite_reward(sample.reference_id, key)
            self.assertEqual((waiting.state, waiting.order_id), ('WAITING', first.id))
        due = self.complete(sample, first)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            change = AdminAuditLog.objects.get(resource='invite-reward-rule', object_id=str(original))
            with transaction.atomic(using=sample.store.database_alias):
                prior = dict(change.request_body)
                prior.pop(PAYMENT_CUTOFF)
                AdminAuditLog.objects.filter(pk=change.pk).update(request_body=prior)
                self.assertEqual(award_invite_reward(sample.reference_id, key).state, 'REVIEW')
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertEqual(award_invite_rewards(), 1)
            receipt = award_invite_reward(sample.reference_id, key).receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount, receipt.earlier_payments),
                             (first.payment.pk, original, 250, []))
            self.assertEqual(award_invite_rewards(), 0)

    def test_registration_uses_original_payment_time_instead_of_order_creation(self):
        sample = self.invite()
        original = self.configure(sample)
        early = self.pay(sample, 'early-order')
        later = self.pay(sample, 'later-order')
        due = self.complete(sample, later)
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            binding = AdminAuditLog.objects.get(resource=AUDIT_RESOURCE)
            before = binding.created_at - timedelta(seconds=2)
            # Model the retained order drafted before registration. Keep its actual
            # successful buyer PAY, so its original position remains observable.
            Order.objects.filter(pk=early.id).update(created_at=before, inviter_id=None, inviter_account_id=None)
            pending = award_invite_reward(sample.reference_id, key)
            self.assertEqual((pending.state, pending.order_id), ('WAITING', early.id))
            with transaction.atomic(using=sample.store.database_alias):
                Transaction.objects.filter(pk=early.payment.pk).update(created_at=before+timedelta(seconds=1))
                receipt = award_invite_reward(sample.reference_id, key).receipt
                self.assertEqual((receipt.payment_id, receipt.earlier_payments), (later.payment.pk, []))
                transaction.set_rollback(True, using=sample.store.database_alias)
        due = self.complete(sample, early)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.receipt.payment_id, decision.receipt.rule_id),
                             ('AWARDED', early.payment.pk, original))

    @skipUnless(connection.vendor == 'mysql', 'Requires independent InnoDB transactions')
    @override_settings(BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_rule_publication_and_couponless_payment_in_both_commit_orders(self):
        def run(sample, action, callback=None):
            close_old_connections()
            try:
                if callback is None:
                    return action()
                with connections[sample.store.database_alias].execute_wrapper(callback):
                    return action()
            finally:
                close_old_connections()

        for config_first, slug, alias, host in ((False, 'shenglang', 'store_a', FIRST_HOST),
                                                (True, 'xinan', 'store_b', SECOND_HOST)):
            with self.subTest(store=slug):
                sample = self.invite(slug, alias, host)
                old = self.configure(sample, minimum=10000)
                with store_context(sample.store):
                    offer = make_service(experience_kind='NEW_FIRST', service_type='EXPERIENCE',
                                         platform='PC', price=1000)
                held, resume, attempted = Event(), Event(), Event()
                before_debit = []
                model = InviteRewardRuleVersion if config_first else Transaction
                original_create = model.objects.create

                def hold(**kwargs):
                    result = original_create(**kwargs)
                    if config_first or kwargs.get('tx_type') == Transaction.TxType.PAY:
                        held.set()
                        self.assertTrue(resume.wait(12))
                    return result

                def observe(execute, sql, params, many, context):
                    if 'engagement_cluboperationconfig' in sql and 'FOR UPDATE' in sql.upper():
                        before_debit.append('rules')
                        attempted.set()
                    elif 'INSERT INTO' in sql.upper() and 'wallet_transaction' in sql:
                        before_debit.append('debit')
                        attempted.set()
                    return execute(sql, params, many, context)

                def pay():
                    return self.pay(sample, 'no-coupon', service=offer)

                def publish():
                    return self.configure(sample, old, minimum=10000, points=500, key='second-rule')

                first, second = (publish, pay) if config_first else (pay, publish)
                with ThreadPoolExecutor(2) as pool, patch.object(model.objects, 'create', side_effect=hold):
                    leading = pool.submit(run, sample, first)
                    try:
                        self.assertTrue(held.wait(12))
                        following = pool.submit(run, sample, second, observe)
                        self.assertTrue(attempted.wait(12))
                        self.assertEqual(before_debit[0], 'rules')
                    finally:
                        resume.set()
                    first_result, second_result = leading.result(20), following.result(20)
                new, paid = (first_result, second_result) if config_first else (second_result, first_result)
                due = self.complete(sample, paid)
                with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
                    cutoff = InviteRewardRuleVersion.objects.get(pk=new).request.response[PAYMENT_CUTOFF]
                    self.assertEqual(paid.payment.pk > cutoff, config_first)
                    decision = award_invite_reward(sample.reference_id, f'auto:invite-reward:{sample.reference_id}')
                    self.assertEqual((decision.receipt.rule_id, decision.receipt.ledger.amount),
                                     (new, 500) if config_first else (old, 250))

    def test_paid_daily_offer_needs_verified_payment_before_advancing(self):
        sample = self.invite()
        original = self.configure(sample, minimum=5001)
        with store_context(sample.store):
            daily = make_service(experience_kind='DAILY', service_type='EXPERIENCE', platform='PC', price=500)
        first = self.pay(sample, 'daily-before-ordinary', service=daily)
        later_version = self.configure(sample, original, minimum=10000, points=500, key='second-rule')
        later = self.pay(sample, 'later-ordinary')
        self.configure(sample, later_version, minimum=11000, points=800, key='third-rule')
        due = max(self.complete(sample, later), self.complete(sample, first))
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            with transaction.atomic(using=sample.store.database_alias):
                Transaction.objects.filter(pk=first.payment.pk).update(status='PENDING')
                self.assertEqual(award_invite_rewards(), 0)
                pending = award_invite_reward(sample.reference_id, key)
                self.assertEqual((pending.state, pending.order_id), ('REVIEW', first.id))
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertEqual(award_invite_rewards(), 1)
            receipt = award_invite_reward(sample.reference_id, key).receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (later.payment.pk, later_version, 500))
            self.assertEqual(receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': original,
                'paid_coin_hundredths': 5000, 'refunded_coin_hundredths': 0, 'refund_ids': [],
                'reason': 'BELOW_MINIMUM',
            }])

    def test_negotiated_provider_debit_is_verified_separately_from_customer_refund(self):
        sample = self.invite()
        original = self.configure(sample, minimum=1001)
        first = self.pay(sample, 'provider-bears-part')
        later_version = self.configure(sample, original, minimum=10000, points=500, key='later-rule')
        later = self.pay(sample, 'ordinary-after-refund')
        with store_context(sample.store):
            legacy_provider = get_user_model().objects.get(username=first.provider.username)
            wallet = get_wallet(user=legacy_provider, account=first.provider)
            wallet.balance = 100
            wallet.save(update_fields=['balance'])
        due = max(self.complete(sample, later), self.partial_refund(sample, first, refund_units=900, retained_units=0))
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            refund = Order.objects.get(pk=first.id).refund_records.get()
            execution = refund.negotiation_execution
            credit = execution.customer_transaction
            share = execution.shares.get()
            debit = share.wallet_transaction
            self.assertEqual((credit.wallet_id, credit.amount), (first.payment.wallet_id, 900))
            self.assertEqual((debit.wallet_id, debit.amount, share.pending_deduction), (wallet.pk, -100, 800))
            for row, wrong in ((debit, {'operator_account_id': None}), (debit, {'status': 'PENDING'}),
                               (debit, {'coin_units_per_coin': 100}), (credit, {'status': 'PENDING'}),
                               (credit, {'wallet_id': wallet.pk})):
                with self.subTest(wrong=wrong, transaction_id=row.pk), transaction.atomic(using=sample.store.database_alias):
                    Transaction.objects.filter(pk=row.pk).update(**wrong)
                    result = award_invite_reward(sample.reference_id, key)
                    self.assertEqual((result.state, result.order_id), ('REVIEW', first.id))
                    self.assertFalse(InviteRewardReceipt.objects.exists())
                    self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                    transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertEqual(award_invite_rewards(), 1)
            receipt = award_invite_reward(sample.reference_id, key).receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (later.payment.pk, later_version, 500))
            self.assertEqual(receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': original,
                'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 9000, 'refund_ids': [refund.pk],
                'reason': 'BELOW_MINIMUM',
            }])
            self.assertEqual(award_invite_rewards(), 0)

    def test_real_partial_refund_meets_original_threshold_at_equality(self):
        sample = self.invite()
        version = self.configure(sample, minimum=7000)
        order = self.pay(sample, 'part-order')
        self.configure(sample, version, minimum=9000, points=500, key='config-two')
        due = self.partial_refund(sample, order)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            result = award_invite_reward(sample.reference_id, 'award-part')
            self.assertEqual(result.state, 'AWARDED')
            receipt = result.receipt
            self.assertEqual((receipt.rule_id, receipt.ledger.amount), (version, 250))
            self.assertEqual((receipt.paid_coin_hundredths, receipt.refunded_coin_hundredths), (10000, 3000))
            self.assertEqual(receipt.refund_ids, list(Order.objects.get(pk=order.id).refund_records.values_list('pk', flat=True)))

    def test_failed_receipt_rolls_back_points_and_original_key_and_later_refund_keeps_award(self):
        sample = self.invite()
        self.configure(sample)
        order = self.pay(sample, 'later-refund-order')
        due = self.complete(sample, order)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            with patch.object(InviteRewardReceipt.objects, 'create', side_effect=RuntimeError('receipt write failed')):
                with self.assertRaisesMessage(RuntimeError, 'receipt write failed'):
                    award_invite_reward(sample.reference_id, 'retry-award')
            self.assertFalse(IdempotencyKey.objects.filter(account=sample.inviter, request_id='retry-award').exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
            awarded = award_invite_reward(sample.reference_id, 'retry-award').receipt

        # Replay a timely case becoming available to the verifier after the earlier evaluation.
        self.result(sample.buyer.post(f'/api/orders/orders/{order.id}/aftersale/', {
            'reason': '隔离退款账证补到', 'client_request_id': 'timely-case',
        }, format='json'))
        later = due + timedelta(seconds=10)
        with patch('django.utils.timezone.now', return_value=later):
            self.full_refund(sample, order, 'later-refund')
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=later):
            self.assertEqual(Order.objects.get(pk=order.id).payment_status, 'REFUNDED')
            credit = Transaction.objects.get(order_id=order.id, tx_type='REFUND', status='SUCCESS')
            self.assertGreater(credit.created_at, awarded.created_at)
            replay = award_invite_reward(sample.reference_id, 'retry-award')
            self.assertEqual((replay.state, replay.receipt.pk, replay.receipt.ledger_id),
                             ('REPLAYED', awarded.pk, awarded.ledger_id))
            self.assertEqual(replay.receipt.refunded_coin_hundredths, 0)
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 250)

    def test_rules_and_grants_are_tenant_scoped_with_equal_numeric_ids(self):
        first = self.invite()
        second = self.invite('xinan', 'store_b', SECOND_HOST)
        self.assertEqual(first.reference_id, second.reference_id)
        keys = {'expected_version': 0, 'minimum_net_coin_hundredths': 9000,
                'reward_point_hundredths': 250, 'client_request_id': 'config-one'}
        with store_context(first.store):
            reader, _, _ = _staff('engagement:view')
            manager, _, _ = _staff('role:edit')
        self.assertEqual(reader.put(RULE_URL, keys, format='json').status_code, 403)
        self.assertEqual(first.editor.put(RULE_URL, keys, format='json', HTTP_X_STORE_SLUG=second.store.slug).status_code, 400)
        self.configure(first)
        self.configure(second, points=800)
        replay = self.result(first.editor.put(RULE_URL, keys, format='json'))
        self.assertTrue(replay['replayed'])
        self.assertEqual(first.editor.put(RULE_URL, {**keys, 'reward_point_hundredths': 400}, format='json').status_code, 409)
        self.assertEqual(first.editor.put(RULE_URL, {**keys, 'client_request_id': 'stale-config'}, format='json').status_code, 409)
        self.result(manager.patch(f'/api/admin/roles/{first.editor_role.pk}/', {'permissions': ['engagement:view']},
                                  format='json'))
        self.assertEqual(self.result(first.editor.get(RULE_URL))['version'], replay['version'])
        self.assertEqual(first.editor.put(RULE_URL, keys, format='json').status_code, 403)
        before, other = (self.pay(sample, 'same-local-order') for sample in (first, second))
        self.assertEqual((before.id, before.payment.pk), (other.id, other.payment.pk))
        for sample, order, points in ((first, before, 250), (second, other, 800)):
            due = self.complete(sample, order)
            with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
                awarded = award_invite_reward(sample.reference_id, 'same-local-award')
                self.assertEqual((awarded.state, awarded.receipt.ledger.amount), ('AWARDED', points))
                self.assertEqual(InviteRewardReceipt.objects.count(), 1)
                self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, points)

    def retire(self, sample, account):
        url = f'/api/admin/users/{account.pk}/'
        preview = self.result(sample.operator.get(url + 'retire-preview/'))
        self.assertTrue(preview['can_retire'], preview)
        self.result(sample.operator.post(url + 'retire/', {
            'reason': '隔离核对已达标退店补发', 'confirm': True,
            'confirmation_token': preview['confirmation_token'],
        }, format='json'))

    def test_periodic_award_after_buyer_retires_in_both_stores(self):
        local_ids = []
        for alias, slug, host in (('store_a', 'shenglang', FIRST_HOST), ('store_b', 'xinan', SECOND_HOST)):
            sample = self.invite(slug, alias, host, with_balance=False)
            buyer = sample.buyer_account
            with store_context(sample.store):
                wallet = get_wallet(account_id=buyer.pk)
                wallet.balance = 1700
                wallet.save(update_fields=['balance'])
                PointFundingLot.objects.create(account=buyer, source_key='qa-opening-principal',
                                               kind='PREPAID', remaining=1700)
                SystemConfig.objects.update_or_create(key='settlement_clock_rules', defaults={
                    'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
                })
                auditor, _, _ = _staff('report:view', 'report:audit')
            original_rule = self.configure(sample)
            first = self.pay(sample, 'first-order')
            if alias == 'store_a':
                rule = self.configure(sample, original_rule, points=500, key='config-two')
            else:
                rule = original_rule
            self.partial_refund(sample, first)
            second = self.pay(sample, 'second-order')
            if alias == 'store_b':
                self.configure(sample, original_rule, minimum=11000, points=750, key='config-two')
            local_ids.append((buyer.pk, sample.reference_id, first.id, second.id,
                              first.payment.pk, second.payment.pk))
            self.complete(sample, second)
            with store_context(sample.store):
                orders = list(Order.objects.filter(pk__in=[first.id, second.id]).order_by('pk'))
            for paid in (first, second):
                with store_context(sample.store):
                    report = ProviderReport.objects.get(order_id=paid.id)
                for kind in ('COMPLETION', 'RESULT'):
                    self.result(paid.player.post(f'/api/wallet/reports/{report.pk}/images/',
                                                 {'kind': kind, 'image': screenshot()}, format='multipart'))
                self.result(paid.player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
                self.result(auditor.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            with store_context(sample.store):
                for order in orders:
                    process_order(order.pk)
                    order.refresh_from_db()
                    self.assertIsNotNone(order.settled_at)
                wallet.refresh_from_db()
                self.assertEqual(wallet.balance, 0)
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
            self.retire(sample, buyer)
            with store_context(sample.store):
                buyer.refresh_from_db()
                self.assertEqual((buyer.business_cycle, buyer.license_membership_active), (2, False))
                audit = RetirementAudit.objects.get(account=buyer, business_cycle=1)
                self.assertTrue(all(order.settled_at <= audit.created_at for order in orders))
                refund = orders[0].refund_records.get()
                refund_credit = orders[0].transactions.get(wallet=wallet, status='SUCCESS', tx_type='REFUND')
                self.assertEqual((first.payment.amount, second.payment.amount, refund_credit.amount), (-1000, -1000, 300))
                self.assertEqual((first.payment.balance_before, second.payment.balance_after), (1700, 0))
                request_id = f'auto:invite-reward:{sample.reference_id}'
                after_cutoff = audit.created_at + timedelta(seconds=1)
                with transaction.atomic(using=alias):
                    orders[0].aftersales.update(resolved_at=after_cutoff)
                    pending = award_invite_reward(sample.reference_id, request_id)
                    self.assertEqual((pending.state, pending.order_id), ('REVIEW', first.id))
                    transaction.set_rollback(True, using=alias)
                with transaction.atomic(using=alias):
                    Order.objects.filter(pk=second.id).update(settled_at=after_cutoff)
                    pending = award_invite_reward(sample.reference_id, request_id)
                    self.assertEqual((pending.state, pending.order_id), ('REVIEW', second.id))
                    transaction.set_rollback(True, using=alias)
                with transaction.atomic(using=alias):
                    self.retire(sample, sample.inviter)
                    self.assertEqual(award_invite_reward(sample.reference_id, request_id).state, 'REVIEW')
                    transaction.set_rollback(True, using=alias)
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                self.assertEqual(award_invite_rewards(), 1)
                self.assertEqual(award_invite_rewards(), 0)
                state = award_invite_reward(sample.reference_id, request_id)
                self.assertEqual((state.state, state.order_id), ('REPLAYED', second.id))
                receipt = state.receipt
                self.assertEqual((receipt.rule_id, receipt.payment_id, receipt.buyer_business_cycle),
                                 (rule, second.payment.pk, 1))
                self.assertEqual((receipt.paid_coin_hundredths, receipt.refunded_coin_hundredths), (10000, 0))
                self.assertEqual(receipt.earlier_payments, [{
                    'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': original_rule,
                    'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 3000,
                    'refund_ids': [refund.pk], 'reason': 'BELOW_MINIMUM',
                }])
                points = 500 if alias == 'store_a' else 250
                self.assertEqual(receipt.ledger.amount, points)
                self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, points)
                self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)
                with self.assertRaises(InviteRewardConflict):
                    award_invite_reward(sample.reference_id, 'different-request')
        self.assertEqual(local_ids[0], local_ids[1])

    def test_original_invitation_does_not_cover_reentered_buyers_new_paid_order(self):
        sample = self.invite(with_balance=False)
        self.configure(sample)
        buyer = sample.buyer_account
        self.retire(sample, buyer)
        with store_context(sample.store):
            buyer.refresh_from_db()
            self.assertFalse(buyer.license_membership_active)
            sample.buyer = _client(buyer, sample.host)
            buyer.refresh_from_db()
            self.assertEqual((buyer.business_cycle, buyer.inviter_id), (2, sample.inviter.pk))
            self.seed_principal(buyer)
        order = self.pay(sample, 'new-cycle-paid-order')
        due = self.complete(sample, order)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(Order.objects.get(pk=order.id).business_cycle, buyer.business_cycle)
            result = award_invite_reward(sample.reference_id, 'old-cycle-award')
            self.assertEqual(result.state, 'NOT_QUALIFIED')
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

    def test_store_license_blocks_new_award_and_config_but_allows_original_config_replay(self):
        sample = self.invite()
        version = self.configure(sample)
        order = self.pay(sample, 'license-order')
        due = self.complete(sample, order)
        with override_settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True):
            previous = {'expected_version': 0, 'minimum_net_coin_hundredths': 9000,
                        'reward_point_hundredths': 250, 'client_request_id': 'config-one'}
            self.assertTrue(self.result(sample.editor.put(RULE_URL, previous, format='json'))['replayed'])
            update = {**previous, 'expected_version': version, 'client_request_id': 'new-config'}
            denied = sample.editor.put(RULE_URL, update, format='json')
            self.assertEqual(denied.status_code, 403, denied.data)
            with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
                result = award_invite_reward(sample.reference_id, 'license-award')
                self.assertEqual((result.state, result.order_id), ('REVIEW', order.id))
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                self.assertFalse(InviteRewardReceipt.objects.exists())

    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL row locks')
    def test_concurrent_same_request_returns_one_original_points_ledger(self):
        sample = self.invite()
        self.configure(sample)
        order = self.pay(sample, 'race-order')
        due = self.complete(sample, order)
        ready = Barrier(2)

        def run():
            close_old_connections()
            try:
                with store_context(sample.store):
                    ready.wait(timeout=10)
                    result = award_invite_reward(sample.reference_id, 'same-concurrent-award')
                    return result.state, result.receipt.ledger_id
            finally:
                close_old_connections()

        with patch('django.utils.timezone.now', return_value=due), ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: run(), range(2)))
        self.assertCountEqual([state for state, _ in outcomes], ['AWARDED', 'REPLAYED'])
        self.assertEqual(outcomes[0][1], outcomes[1][1])
        with store_context(sample.store):
            self.assertEqual(InviteRewardReceipt.objects.count(), 1)
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)


@override_settings(WECHAT_DIRECT_DOMAIN_TESTING=True)
class InviteRewardChannelOrderingTests(FeeFixture, TestCase):
    def setUp(self):
        from orders.direct_payment import test_domain_available

        if not test_domain_available():
            self.skipTest('Requires the isolated order-payment simulator')
        super().setUp()

    def test_channel_receipt_is_only_an_ordering_barrier(self):
        from orders.direct_payment import confirm_verified_payment

        intent = self.prepare()

        def candidates(registered_at=None):
            order = Order.objects.get(pk=intent.order_id)
            return [(at, payment) for at, _, _, payment in _payment_candidates([order], registered_at=registered_at)]

        self.assertEqual(candidates(), [])
        with transaction.atomic():
            evidence = replace(self.evidence(intent), paid_at=timezone.now() + timedelta(days=1))
            review = confirm_verified_payment(intent.order_id, evidence)
            self.assertEqual((review.status, review.order.payment_status), ('REVIEW', 'UNPAID'))
            self.assertEqual(candidates(), [(review.order.created_at, None)])
            transaction.set_rollback(True)
        paid = confirm_verified_payment(intent.order_id, self.evidence(intent))
        self.assertEqual(paid.status, 'PAID')
        self.assertLess(intent.created_at, paid.paid_at)
        self.assertEqual(candidates(), [(paid.paid_at, None)])
        self.assertEqual(candidates(intent.created_at), [(paid.paid_at, None)])
        self.assertEqual(candidates(paid.paid_at + timedelta(microseconds=1)), [])
