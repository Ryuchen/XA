"""Use the two original staff winners and the same verified platform receipt."""
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import DatabaseError, connections, transaction as database_transaction

from coupons.models import Coupon, UserCoupon
from engagement.confirmation import process_order
from orders.models import (
    Order, OrderAddonPayment, OrderFinancialLock, OrderPointsFundingAction, OrderPointsFundingAllocation,
    OrderPreciseFundingRelease, ServiceAddonConfiguration, ServiceAddonPriceOption,
)
from orders.tests.factories import make_order, make_promotion, make_service, make_user
from orders.tests.test_release_flow import screenshot
from stores.context import store_context
from stores.db import transaction
from stores.models import PlatformAuditEvent, PlatformPointsFundingOperation
from users import receipt_usage_ledger
from users.models import PassRefundRepaymentReceipt
from users.receipt_usage_models import PassReceiptUsageEvent
from wallet.models import SettlementClockEvidence, Transaction, Wallet


@contextmanager
def observe_money_locks(test, order_id, receipt_id, *, refund=False):
    connection = connections[test.second.database_alias]
    locks = []
    tables = {connection.ops.quote_name(model._meta.db_table): model
              for model in (Order, OrderFinancialLock, PassRefundRepaymentReceipt, Wallet)}

    def trace(execute, sql, params, many, context):
        if 'FOR UPDATE' in sql.upper():
            table = sql.partition(' FROM ')[2].split(' ', 1)[0]
            if table in tables:
                locks.append((tables[table], tuple(params or ())))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(trace):
        yield
    test.assertEqual({params for model, params in locks if model is Order}, {(order_id,)})
    test.assertIn((PassRefundRepaymentReceipt, (receipt_id,)), locks)
    models = [model for model, _ in locks]
    test.assertLess(models.index(Order), models.index(OrderFinancialLock))
    test.assertLess(models.index(OrderFinancialLock), models.index(PassRefundRepaymentReceipt))
    if refund:
        test.assertLess(models.index(PassRefundRepaymentReceipt), models.index(Wallet))


def verified_allocation(test, payload, response, claim_id=None):
    operation = PlatformPointsFundingOperation.objects.select_related('claim').get(pk=response['operation_id'])
    claim = operation.claim
    key = f'points:{operation.pk.hex}'
    action = OrderPointsFundingAction.objects.select_related('allocation__receipt').get(pk=operation.tenant_action_id)
    row = action.allocation
    test.assertEqual((str(operation.request_id), claim.store_id, action.request_key, row.request_key,
                      row.pk, row.service_order_id, row.amount, row.coin_units_per_coin),
                     (payload['request_id'], test.second.pk, key, key, response['allocation_id'],
                      payload['order_id'], payload['amount'], 100))
    test.assertEqual((claim.tenant_receipt_id, row.receipt.request_key, row.receipt.external_reference),
                     (row.receipt_id, f'platform:{claim.pk.hex}', test.data['external_reference']))
    if claim_id is not None:
        test.assertEqual(claim.pk, claim_id)
    test.assertIsNotNone(row.receipt.verified_at)
    test.assertLessEqual(row.receipt.verified_at, row.created_at)
    test.assertLessEqual(action.created_at, operation.completed_at)
    test.assertTrue(PassReceiptUsageEvent.objects.filter(
        state_id=row.receipt_id, kind='ORDER_100', request_key=f'order:{key}',
        allocation_key=f'order:{row.pk}', amount=row.amount).exists())
    return operation, row


def _partial_refund(test, order, players, reviewer, reservation, payments, allocation_url, allocation, auth, reserved,
                    refund_addon_index):
    paid, _, paid_url, paid_receipt = payments[refund_addon_index]
    sibling, sources, pay_url, pay_receipt = payments[1 - refund_addon_index]
    test.assertEqual((paid.intent.config_version, sibling.intent.config_version),
                     (refund_addon_index + 1, 2 - refund_addon_index))
    key = str(uuid4())
    case = test.ok(test.admin.post('/api/admin/aftersales/open-negotiation/', {
        'order_id': order.pk, 'addon_payment_id': paid.pk, 'reason': '仅退该笔未履行部分',
        'client_request_id': key, 'affected_provider_account_ids': [paid.intent.provider_id],
        'affected_segment_ids': [paid.intent.segment_id],
    }, format='json'))
    proposals = f'/api/admin/orders/{order.pk}/addons/payments/{paid.pk}/refund-proposals/'
    body = {'case_id': case['id'], 'case_request_id': key, 'request_id': str(uuid4()), 'create_only': True,
            'amount_raw': 500, 'coin_units_per_coin': 100, 'explanation': '按原付款本金退还'}
    invalid = test.admin.post(proposals, {**body, 'amount_raw': 9400}, format='json')
    test.assertEqual(invalid.status_code, 400, invalid.data)
    test.assertFalse(paid.refund_proposals.exists())
    proposal = test.ok(test.admin.post(proposals, body, format='json'))
    customer_path = f'/api/orders/orders/{order.pk}/addons/payments/{paid.pk}/refund-proposals/{proposal["id"]}/'
    for participant in (test.boss, players[1]):
        test.ok(participant.post(customer_path, {'accepted': True}, format='json'))

    execute = f'{proposals}{proposal["id"]}/execute/'
    receipt = f'{proposals}{proposal["id"]}/execution-receipt/'
    wallet_id = paid.buyer_transaction.wallet_id
    before = Wallet.objects.get(pk=wallet_id).balance
    with observe_money_locks(test, order.pk, reservation.receipt_id, refund=True):
        result = test.ok(test.admin.post(execute, {}, format='json'))['execution_receipt']
    refund = paid.refund_records.get(pk=result['refund_id'])
    test.assertEqual((refund.buyer_transaction.amount, refund.buyer_coin_units_per_coin,
                      refund.buyer_transaction.wallet_id, refund.provider_transaction_id), (500, 100, wallet_id, None))
    test.assertEqual(list(refund.earning_deductions.values_list('payment_id', 'segment_id', 'amount')),
                     [(paid.pk, paid.intent.segment_id, 50)])
    refunded = list(paid.allocations.filter(refunded_amount__gt=0).values_list('kind', 'refunded_amount'))
    test.assertEqual({kind for kind, _ in refunded}, {'PREPAID'})
    test.assertEqual(sum(value for _, value in refunded), 500)
    test.assertEqual(list(sibling.allocations.order_by('pk').values_list(
        'lot_id', 'kind', 'amount', 'refunded_amount')), sources)
    run = refund.funding_release_run
    test.assertEqual((run.allocated_before, run.required_amount, run.released_amount), (1498, 1498, 0))
    test.assertFalse(run.releases.exists())
    test.assertFalse(PassReceiptUsageEvent.objects.filter(state_id=reservation.receipt_id, kind='RELEASE_100').exists())
    test.assertEqual(test.ok(test.admin.get(receipt))['execution_receipt'], result)
    for _ in range(2):
        test.assertEqual(test.ok(test.admin.post(execute, {}, format='json'))['execution_receipt'], result)
    test.assertEqual(Wallet.objects.get(pk=wallet_id).balance, before + 500)
    test.assertEqual(order.addon_refunds.count(), 1)
    test.assertEqual(test.ok(test.client.post(allocation_url, allocation, format='json', **auth)), reserved)
    wrong_store = allocation_url.replace('/xinan/', '/shenglang/')
    test.assertEqual(test.client.post(wrong_store, allocation, format='json', **auth).status_code, 404)
    with transaction.atomic():
        type(run).objects.filter(pk=run.pk).update(required_amount=1497)
        test.assertIsNone(test.ok(test.admin.get(receipt))['execution_receipt'])
        test.assertEqual(test.admin.post(execute, {}, format='json').status_code, 400)
        transaction.set_rollback(True)
    with transaction.atomic():
        snapshot = [row[:3] + [False] for row in run.allocation_snapshot]
        type(run).objects.filter(pk=run.pk).update(allocation_snapshot=snapshot)
        test.assertIsNone(test.ok(test.admin.get(receipt))['execution_receipt'])
        test.assertEqual(test.admin.post(execute, {}, format='json').status_code, 400)
        transaction.set_rollback(True)
    test.ok(test.admin.post(f'/api/admin/aftersales/{case["id"]}/resolve/', {'resolution': '原号返还已核对'},
                            format='json'))
    path = f'/api/orders/orders/{order.pk}/'
    accounts = order.providers.order_by('pk').values_list('provider_account_id', flat=True)
    for player in players:
        test.ok(player.post(path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
    for player, account in zip(players, accounts, strict=True):
        test._approve_staff_negotiated_refund(order, player, reviewer, account=account)
    process_order(order.pk)
    order.refresh_from_db()
    test.assertIsNotNone(order.settled_at)
    test.assertEqual(list(order.precise_settlement.shares.order_by('pk').values_list(
        'income_transaction__amount', flat=True)), [1349, 1349])
    test.assertEqual((paid.settlements.get().income_transaction.amount, sibling.settlements.get().income_transaction.amount),
                     (8800, 9300))
    test.assertEqual(test.ok(test.boss.post(paid_url, {}, format='json')), paid_receipt)
    test.assertEqual(test.ok(test.boss.post(pay_url, {}, format='json')), pay_receipt)
    test.assertEqual(test.ok(test.admin.get(receipt))['execution_receipt'], result)
    unaffected = order.precise_settlement.shares.exclude(
        provider_account_id=paid.intent.provider_id).get()
    test.assertGreater(unaffected.income_transaction.created_at, refund.created_at)
    test.assertGreater(unaffected.income_transaction_id, refund.buyer_transaction_id)
    with transaction.atomic():
        # Preserve both original wallet rows and the refund execution, and model an equal clock tick.
        Transaction.objects.filter(pk__in=[unaffected.income_transaction_id, refund.buyer_transaction_id]).update(
            created_at=refund.created_at)
        type(unaffected).objects.filter(pk=unaffected.pk).update(posted_at=refund.created_at)
        type(unaffected.assignment).objects.filter(pk=unaffected.assignment_id).update(settled_at=refund.created_at)
        test.assertEqual(SettlementClockEvidence.objects.filter(order=order, subject_type='PRECISE_SHARE',
            subject_id=unaffected.pk, operation='PERSON').update(observed_at=refund.created_at), 1)
        test.assertEqual(test.ok(test.admin.get(receipt))['execution_receipt'], result)
        test.assertEqual(test.ok(test.admin.post(execute, {}, format='json'))['execution_receipt'], result)

        Transaction.objects.filter(pk=unaffected.income_transaction_id).update(order=None)
        test.assertIsNone(test.ok(test.admin.get(receipt))['execution_receipt'])
        test.assertEqual(test.admin.post(execute, {}, format='json').status_code, 400)
        transaction.set_rollback(True)
    with transaction.atomic():
        Transaction.objects.filter(pk=unaffected.income_transaction_id).update(
            created_at=refund.buyer_transaction.created_at - timedelta(microseconds=1))
        test.assertIsNone(test.ok(test.admin.get(receipt))['execution_receipt'])
        test.assertEqual(test.admin.post(execute, {}, format='json').status_code, 400)
        transaction.set_rollback(True)
    test.assertEqual(test.ok(test.admin.get(receipt))['execution_receipt'], result)


def exercise(test, order, players, reviewer, allocation_url, allocation, auth, *, settle_without_refund,
             two_addons=False, refund_addon_index=None):
    path = f'/api/orders/orders/{order.pk}/'
    for player in players:
        test.ok(player.post(path + 'start/', {'entry_image': screenshot()}, format='multipart'))
    order.refresh_from_db()
    addon = make_service(name='本人独立加购', game_category=order.service.game_category, is_addon=True)
    config = ServiceAddonConfiguration.objects.create(service=order.service, addon=addon, enabled=True,
                                                       condition_mode='NONE', version=1)
    ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1000)
    role = test.staff.admin_membership.roles.get()
    role.permissions += ['wallet:recharge', 'support:edit', 'order:settle']
    role.save(update_fields=['permissions'])
    test.ok(test.admin.post('/api/admin/wallets/recharge/', {
        'account_id': test.account.pk, 'amount': 20000, 'gift_amount': 2000, 'coin_units_per_coin': 100,
        'trade_no': 'staff-team-addon-topup', 'proof_image': screenshot(), 'client_request_id': str(uuid4()),
    }, format='multipart'))
    accounts = list(order.providers.order_by('pk').values_list('provider_account_id', flat=True))
    selection = {
        'addon_id': addon.pk, 'provider_account_id': accounts[1], 'unit': 'HOUR', 'quantity': 1,
        'configuration_version': 1, 'request_id': str(uuid4()), 'expected_amount': 10000,
        'coin_units_per_coin': 100, 'gift_balance_amount': 700, 'compensation_balance_amount': 0,
    }
    intent = test.ok(test.boss.post(path + 'addons/intents/', selection, format='json'))
    pay = path + f'addons/intents/{intent["id"]}/pay/'
    before = Wallet.objects.get(pk=order.precise_settlement.payment.wallet_id).balance
    denied = test.boss.post(pay, {}, format='json')
    test.assertEqual(denied.status_code, 400, denied.data)
    test.assertFalse(OrderAddonPayment.objects.filter(intent__order=order).exists())
    test.assertEqual(Wallet.objects.get(pk=order.precise_settlement.payment.wallet_id).balance, before)
    allocation = {**allocation, 'request_id': str(uuid4())}
    reserved = test.ok(test.client.post(allocation_url, allocation, format='json', **auth))
    operation, original = verified_allocation(test, allocation, reserved)
    test.assertEqual((original.amount, original.receipt.amount), (1498, 150))
    with observe_money_locks(test, order.pk, original.receipt_id, refund=True):
        receipt = test.ok(test.boss.post(pay, {}, format='json'))
    paid = OrderAddonPayment.objects.get(pk=receipt['payment_id'])
    debit = paid.buyer_transaction
    test.assertEqual((debit.amount, debit.coin_units_per_coin, debit.wallet_id, paid.intent.provider_id),
                     (-10000, 100, order.precise_settlement.payment.wallet_id, accounts[1]))
    test.assertEqual(test.ok(test.boss.post(pay, {}, format='json')), receipt)
    addon_sources = list(paid.allocations.order_by('pk').values_list('lot_id', 'kind', 'amount', 'refunded_amount'))
    test.assertEqual((paid.intent.principal, paid.intent.gift, paid.funding_required), (930, 70, 0))

    payments = [(paid, addon_sources, pay, receipt)]
    if two_addons:
        if refund_addon_index is not None:
            config.version = 2
            config.save(update_fields=['version'])
            selection['configuration_version'] = config.version
        second = test.ok(test.boss.post(path + 'addons/intents/', {
            **selection, 'request_id': str(uuid4()),
        }, format='json'))
        second_pay = path + f'addons/intents/{second["id"]}/pay/'
        before_second = Wallet.objects.get(pk=debit.wallet_id).balance
        with observe_money_locks(test, order.pk, original.receipt_id, refund=True):
            second_receipt = test.ok(test.boss.post(second_pay, {}, format='json'))
        second_payment = OrderAddonPayment.objects.get(pk=second_receipt['payment_id'])
        second_debit = second_payment.buyer_transaction
        test.assertNotEqual(second_debit.pk, debit.pk)
        test.assertEqual(Wallet.objects.get(pk=debit.wallet_id).balance, before_second - 10000)
        test.assertEqual((second_payment.intent.principal, second_payment.intent.gift), (930, 70))
        test.assertEqual((second_debit.amount, second_debit.coin_units_per_coin, second_debit.wallet_id,
                          second_payment.intent.provider_id, second_payment.intent.segment_id,
                          second_payment.funding_required),
                         (-10000, 100, debit.wallet_id, accounts[1], paid.intent.segment_id, 0))
        second_sources = list(second_payment.allocations.order_by('pk').values_list(
            'lot_id', 'kind', 'amount', 'refunded_amount'))
        payments.append((second_payment, second_sources, second_pay, second_receipt))
        test.assertEqual(test.ok(test.client.post(allocation_url, allocation, format='json', **auth)), reserved)
        with transaction.atomic():
            Transaction.objects.filter(pk=second_debit.pk).update(coin_units_per_coin=10)
            blocked = test.client.post(allocation_url, allocation, format='json', **auth)
            test.assertEqual((blocked.status_code, blocked.data['errorCode']), (409, 'POINTS_FUNDING_REVIEW'))
            transaction.set_rollback(True)

    extra = test.ok(test.boss.post(path + 'addons/intents/', {
        **selection, 'provider_account_id': accounts[1] if two_addons else accounts[0], 'request_id': str(uuid4()),
    }, format='json'))
    before_denied = Wallet.objects.get(pk=debit.wallet_id).balance
    denied = test.boss.post(path + f'addons/intents/{extra["id"]}/pay/', {}, format='json')
    test.assertEqual(denied.status_code, 400, denied.data)
    test.assertEqual(OrderAddonPayment.objects.filter(intent__order=order).count(), len(payments))
    test.assertEqual(Wallet.objects.get(pk=debit.wallet_id).balance, before_denied)
    if refund_addon_index is not None:
        config.version = 3
        config.save(update_fields=['version'])
        _partial_refund(test, order, players, reviewer, original, payments, allocation_url, allocation, auth, reserved,
                        refund_addon_index)
        return
    if settle_without_refund:
        for player in players:
            test.ok(player.post(path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
        for player, account in zip(players, accounts, strict=True):
            test._approve_staff_negotiated_refund(order, player, reviewer, account=account)
        process_order(order.pk)
        order.refresh_from_db()
        test.assertIsNotNone(order.settled_at)
        test.assertEqual(list(order.precise_settlement.shares.order_by('pk').values_list(
            'income_transaction__amount', flat=True)), [1349, 1349])
        test.assertEqual(paid.settlements.get().income_transaction.amount, 9300)
        test.assertFalse(OrderPreciseFundingRelease.objects.filter(allocation=original).exists())
        return

    test.service = make_service(price=550, commission_rate=17, commission_override=True)
    test.coupon = UserCoupon.objects.create(account=test.account, coupon=Coupon.objects.create(
        name='另单满53减1', discount_type='THRESHOLD', threshold=530, amount=10))
    test.promo = make_promotion(discount_rate=95)
    with test.settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True):
        target = test.create_discount_order(gift=1700, funding_required=1365)
    with store_context(test.first):
        other_order = make_order(make_user(), pk=target)
        other_before = (other_order.status, other_order.transactions.count(), OrderPointsFundingAllocation.objects.count())
    other_store_url = allocation_url.replace('/xinan/', '/shenglang/')
    reconciliation = '/api/admin/platform/pass-refund-repayments/xinan/reconciliation'

    def available():
        response = test.ok(test.client.get(reconciliation, **auth))
        record = next(row for row in response['claims'] if row['claim_id'] == str(operation.claim_id))
        return record['receipt']['unallocated_coin_hundredths'] if record['receipt'] else None

    def money_state():
        return (Wallet.objects.get(pk=debit.wallet_id).balance, order.transactions.count(),
                list(order.funding_allocations.order_by('pk').values_list('refunded_amount', flat=True)),
                order.refund_records.count(), OrderPreciseFundingRelease.objects.count(),
                list(PassReceiptUsageEvent.objects.filter(state_id=original.receipt_id).order_by('version')
                     .values_list('request_key', 'amount')))

    test.assertEqual(available(), 2)
    execute = None
    rounds = []
    for version, refund_units, release in ((0, 1300, 100), (1, 1200, 1200)):
        target_request = {**allocation, 'request_id': str(uuid4()), 'order_id': target, 'amount': release}
        denied = test.client.post(allocation_url, target_request, format='json', **auth)
        test.assertGreaterEqual(denied.status_code, 400, denied.data)
        opening = test.ok(test.admin.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [accounts[version]],
            'reason': '仅退该席主服务，保留原加购', 'client_request_id': str(uuid4()),
        }, format='json'))
        case = f'/api/admin/aftersales/{opening["id"]}/'
        terms = {'refund_units': refund_units, 'coin_units_per_coin': 100}
        if version == 0:
            no_release = test.admin.get(case + 'negotiation-preview/', {**terms, 'refund_units': 100})
            test.assertEqual(no_release.status_code, 400, no_release.data)
        if version:
            test.assertEqual(case + 'negotiation-execution/', execute)
            before_completion = test.admin.get(case + 'negotiation-preview/', terms)
            test.assertEqual(before_completion.status_code, 400, before_completion.data)
            test.ok(players[1].post(path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
        execute = case + 'negotiation-execution/'
        preview = test.ok(test.admin.get(case + 'negotiation-preview/', terms))
        test.assertEqual(preview['provider_terms'][0]['additional_units'], 0)
        proposal = test.ok(test.admin.post(case + 'negotiation-proposal/', {
            **terms, 'expected_version': version, 'request_id': str(uuid4()), 'explanation': '从本人主单待结返还',
            'provider_terms': [{'account_id': accounts[version], 'retained_units': 1349 - refund_units}],
        }, format='json'))
        for participant in (test.boss, players[version]):
            test.ok(participant.post(path + 'negotiation-proposal/', {
                'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        request = {'proposal_id': proposal['id'], 'client_request_id': str(uuid4())}
        if version:
            before_failure = money_state()
            append = receipt_usage_ledger.append_locked

            def fail_release(receipt_id, **kwargs):
                if kwargs['kind'] == 'RELEASE_100':
                    raise ValidationError('本轮到账用途未写入')
                return append(receipt_id, **kwargs)

            with patch.object(receipt_usage_ledger, 'append_locked', side_effect=fail_release) as deferred:
                failed = test.admin.post(execute, request, format='json')
                test.assertEqual(failed.status_code, 400, failed.data)
                test.assertTrue(any(call.kwargs['kind'] == 'RELEASE_100' for call in deferred.call_args_list))
            test.assertEqual(money_state(), before_failure)
        with observe_money_locks(test, order.pk, original.receipt_id, refund=True):
            posted = test.ok(test.admin.post(execute, request, format='json'))
        rounds.append((request, posted))
        refund = order.refund_records.get(customer_transaction_id=posted['customer_transaction_id'])
        test.assertEqual(refund.client_request_id, request['client_request_id'])
        share = refund.negotiation_execution.shares.get()
        test.assertEqual((refund.customer_transaction.wallet_id, refund.customer_transaction.amount,
                          share.account_id, share.pending_deduction, share.wallet_deduction, share.deposit_deduction),
                         (debit.wallet_id, refund_units, accounts[version], refund_units, 0, 0))
        freed = OrderPreciseFundingRelease.objects.get(refund=refund)
        test.assertEqual((freed.allocation_id, freed.amount), (original.pk, release))
        test.assertTrue(PassReceiptUsageEvent.objects.filter(state_id=original.receipt_id, kind='RELEASE_100',
                        request_key=f'precise-order-release:{freed.pk}', allocation_key=f'order:{original.pk}',
                        amount=release).exists())
        test.assertEqual(available(), 2 + release)
        if version == 0:
            with database_transaction.atomic(using='default'):
                PlatformPointsFundingOperation.objects.filter(pk=operation.pk).update(tenant_action_id=None, completed_at=None)
                test.assertIsNone(available())
                blocked = test.client.post(allocation_url, {**target_request, 'request_id': str(uuid4())}, format='json', **auth)
                test.assertEqual(blocked.status_code, 409, blocked.data)
                database_transaction.set_rollback(True, using='default')
        with transaction.atomic():
            if version == 0:
                Transaction.objects.filter(pk=debit.pk).update(coin_units_per_coin=10)
            else:
                order.refund_records.filter(pk=refund.pk).update(request_fingerprint='0' * 64)
            test.assertIsNone(available())
            blocked = test.client.post(allocation_url, {**target_request, 'request_id': str(uuid4())}, format='json', **auth)
            test.assertEqual(blocked.status_code, 409, blocked.data)
            test.assertEqual(OrderPointsFundingAllocation.objects.filter(service_order_id=target).count(), version)
            transaction.set_rollback(True)
        reuse = {**target_request, 'request_id': str(uuid4())}
        wrong = test.client.post(other_store_url, reuse, format='json', **auth)
        test.assertEqual(wrong.status_code, 404, wrong.data)
        if version:
            write_audit = PlatformAuditEvent.objects.create

            def lose_confirmation(**fields):
                if fields['action'] == 'points_funding.allocate_completed':
                    raise DatabaseError('控制库完成回执未提交')
                return write_audit(**fields)

            with patch.object(PlatformAuditEvent.objects, 'create', side_effect=lose_confirmation):
                uncertain = test.client.post(allocation_url, reuse, format='json', **auth)
            test.assertEqual((uncertain.status_code, uncertain.data['errorCode']), (503, 'POINTS_FUNDING_UNCERTAIN'))
            pending = PlatformPointsFundingOperation.objects.get(request_id=reuse['request_id'])
            test.assertIsNone(pending.tenant_action_id)
            tenant_action = OrderPointsFundingAction.objects.get(request_key=f'points:{pending.pk.hex}')
            test.assertEqual((tenant_action.allocation.service_order_id, tenant_action.allocation.amount), (target, release))
        with observe_money_locks(test, target, original.receipt_id):
            result = test.ok(test.client.post(allocation_url, reuse, format='json', **auth))
        if version:
            test.assertEqual(result['allocation_id'], tenant_action.allocation_id)
        _, assigned = verified_allocation(test, reuse, result, operation.claim_id)
        test.assertEqual(assigned.receipt_id, original.receipt_id)
        test.assertEqual(test.ok(test.client.post(allocation_url, reuse, format='json', **auth)), result)
        conflict = test.client.post(allocation_url, {**reuse, 'amount': release - 1}, format='json', **auth)
        test.assertEqual(conflict.status_code, 409, conflict.data)
        test.assertEqual(available(), 2)
        for key, original_refund in rounds:
            test.assertEqual(test.ok(test.admin.post(execute, key, format='json')), original_refund)
    test.assertEqual(order.refund_records.count(), 2)
    test.assertFalse(order.addon_refunds.exists())
    test.assertEqual(dict(order.funding_allocations.values_list('kind', 'refunded_amount')),
                     {'PREPAID': 1200, 'GIFT': 800, 'COMPENSATION': 500})
    for index, player in enumerate(players):
        test._approve_staff_negotiated_refund(order, player, reviewer, account=accounts[index])
    process_order(order.pk)
    order.refresh_from_db()
    test.assertIsNotNone(order.settled_at)
    for payment, sources, payment_url, original_payment in payments:
        addon_credit = payment.settlements.get().income_transaction
        test.assertEqual((addon_credit.wallet.account_id, addon_credit.amount, addon_credit.coin_units_per_coin),
                         (accounts[1], 9300, 100))
        test.assertEqual({kind: sum(row[2] for row in sources if row[1] == kind)
                          for kind in ('PREPAID', 'GIFT')}, {'PREPAID': 9300, 'GIFT': 700})
        test.assertEqual(list(payment.allocations.order_by('pk').values_list(
            'lot_id', 'kind', 'amount', 'refunded_amount')), sources)
        test.assertEqual(test.ok(test.boss.post(payment_url, {}, format='json')), original_payment)
    process_order(order.pk)
    credit_ids = [payment.settlements.get().income_transaction_id for payment, *_ in payments]
    test.assertEqual(len(set(credit_ids)), len(payments))
    test.assertEqual(Transaction.objects.filter(order=order, tx_type='INCOME', amount=9300).count(), len(payments))
    main_income = list(order.refund_records.order_by('pk').values_list(
        'negotiation_execution__shares__income_transaction__amount', flat=True))
    test.assertEqual(main_income, [49, 149])
    fees = {fee.payment_id: (fee.status, fee.net_original_coin_hundredths, fee.fee_coin_hundredths)
            for fee in order.platform_service_fees.all()}
    test.assertEqual(fees, {order.precise_settlement.payment_id: ('ACCRUED', 400, 4),
                            **{payment.buyer_transaction_id: ('ACCRUED', 10000, 100) for payment, *_ in payments}})
    allocations = OrderPointsFundingAllocation.objects.filter(receipt_id=original.receipt_id).order_by('pk')
    releases = list(OrderPreciseFundingRelease.objects.filter(allocation=original).order_by('pk')
                    .values_list('amount', flat=True))
    test.assertEqual(list(allocations.values_list('service_order_id', 'amount')),
                     [(order.pk, 1498), (target, 100), (target, 1200)])
    test.assertEqual(original.amount - sum(releases), 198)
    test.assertEqual(available(), 2)
    test.assertEqual(test.ok(test.client.post(allocation_url, allocation, format='json', **auth)), reserved)
    test.assertEqual(test.ok(test.boss.post(pay, {}, format='json')), receipt)
    for credit_id in credit_ids:
        with transaction.atomic():
            Transaction.objects.filter(pk=credit_id).update(amount=9299)
            test.assertIsNone(available())
            transaction.set_rollback(True)
    with store_context(test.first):
        other_order.refresh_from_db()
        test.assertEqual((other_order.status, other_order.transactions.count(), OrderPointsFundingAllocation.objects.count()),
                         other_before)
        test.assertFalse(OrderPreciseFundingRelease.objects.exists())
