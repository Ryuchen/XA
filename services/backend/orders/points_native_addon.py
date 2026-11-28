"""Original principal and exact add-on splits for native points payments."""
from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderPointsFundingAllocation, OrderPrestartHandoff
from .points_funding_plan import PointsFundingPlanError, plan_verified_order
from .points_service_payment import uses_native_payment, verify_native_split, verify_payment_source_units
from .settlement import compute_provider_income


def original_split(order, intent):
    """Rebuild the exact split from the original active assignment and payment."""
    assignment = order.providers.filter(released_at__isnull=True).first()
    commission = intent.commission_snapshot
    segment = intent.segment
    if (not uses_native_payment(order) or order.required_provider_count != 1 or not assignment
            or order.providers.count() != 1 or order.service_clock_version is None
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or order.refund_records.exists()
            or intent.confirmation_coin_units_per_coin != COIN_HUNDREDTHS or intent.principal != intent.amount
            or intent.gift or intent.compensation or intent.buyer_id != order.customer_account_id
            or (segment.attribution.order_id, segment.provider_account_id, segment.provider_business_cycle)
            != (order.pk, assignment.provider_account_id, assignment.provider_business_cycle)
            or not segment.started_at or segment.released_at or intent.provider_id != assignment.provider_account_id
            or not isinstance(commission, dict) or commission.get('type') != 'PERCENT'
            or type(commission.get('rate')) is not int or commission['rate'] != assignment.commission_rate):
        raise ValidationError('积分加购的原本金、陪玩或履约段待核对')
    receipt = getattr(order, 'points_redemption', None)
    if receipt is None:
        raise ValidationError('积分加购缺少原付款')
    debit = receipt.payment
    sources = list(order.funding_allocations.select_related('lot'))
    if (debit.order_id != order.pk or debit.wallet.account_id != order.customer_account_id
            or debit.wallet.user_id != order.customer_id or debit.tx_type != Transaction.TxType.PAY
            or debit.status != Transaction.Status.SUCCESS or debit.reversal_of_id or debit.reversals.exists()
            or debit.balance_after != debit.balance_before + debit.amount
            or not debit.created_at <= segment.started_at <= intent.created_at
            or any(row.refunded_amount for row in sources)):
        raise ValidationError('积分加购的原付款或批次待核对')
    verify_payment_source_units(order, debit, sources)
    rate = assignment.commission_rate
    legacy_income = compute_provider_income(order.original_amount, commission_rate=rate)
    verify_native_split(order, receipt, assignment, legacy_income)
    amount = convert_coin_units(intent.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    provider = compute_provider_income(amount, commission_rate=rate)
    return {'version': 1, 'coin_units_per_coin': COIN_HUNDREDTHS, 'main_payment_id': receipt.payment_id,
            'provider_account_id': intent.provider_id, 'segment_id': segment.pk,
            'commission_rate': rate, 'amount': amount, 'provider_income': provider, 'shop_income': amount - provider}


def verify_purchase(order, intent, wallet):
    if (order.status != order.Status.IN_SERVICE or order.settled_at or not wallet
            or wallet.coin_units_per_coin != COIN_HUNDREDTHS or wallet.user_id != order.customer_id
            or wallet.account_id != intent.buyer_id or order.aftersales.filter(status='OPEN').exists()
            or order.addon_intents.filter(payment__isnull=False).exists()
            or has_additional_funding(order)):
        raise ValidationError('积分订单尚不能按百分位支付加购')
    split = original_split(order, intent)
    try:
        plan = plan_verified_order(order.pk)
    except PointsFundingPlanError as exc:
        raise ValidationError(str(exc)) from exc
    if (plan.wallet_store_income is None or plan.additional_store_funding_units
            or not Wallet.objects.filter(account_id=split['provider_account_id'], user_id=order.provider_id,
                                         is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).exists()
            or not Wallet.objects.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME,
                                         is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).exists()):
        raise ValidationError('积分加购的原资金或收款钱包待核对')
    return split


def has_additional_funding(order):
    return OrderPointsFundingAllocation.objects.filter(Q(redemption__order=order) | Q(service_order=order)).exists()


def requires_refund_history_scope(order):
    from .models import OrderAddonPayment, OrderPointsRedemption
    from .precise_addon import PRECISE_PRINCIPAL_SPLIT

    if uses_native_payment(order):
        return True
    return (OrderPointsRedemption.objects.filter(order=order, payment__coin_units_per_coin=COIN_HUNDREDTHS).exists()
            or OrderAddonPayment.objects.filter(intent__order=order, **{
                f'benefit_terms__{PRECISE_PRINCIPAL_SPLIT}__has_key': 'main_payment_id',
            }).exists())


def visible_refund_payments(order, actor):
    from .models import OrderAddonPayment

    payments = OrderAddonPayment.objects.filter(intent__order=order)
    if actor._state.db != order._state.db or not actor.is_active or not actor.can_login:
        return payments.none()
    if (actor.account_type == 'BOSS' and actor.pk == order.customer_account_id
            and actor.business_cycle == order.business_cycle):
        return payments.filter(intent__buyer_id=actor.pk)
    if actor.account_type == 'PROVIDER':
        return payments.filter(intent__provider_id=actor.pk, intent__segment__provider_account_id=actor.pk,
                               intent__segment__provider_business_cycle=actor.business_cycle)
    return payments.none()


def refundable(order, payment, *, case=None):
    if (payment.intent.order_id != order.pk or payment.handovers.exists()
            or payment.settlements.exists()
            or order.providers.filter(settled_at__isnull=False).exists()
            or has_additional_funding(order)
            or (case and (case.affected_provider_account_ids != [payment.intent.provider_id]
                          or case.affected_segment_ids != [payment.intent.segment_id]))):
        return False
    try:
        from .points_native_addon_refund import credited_amount
        from .precise_addon import original_principal_split

        split = original_principal_split(payment)
        returned = credited_amount(payment)
        return bool(split and returned + COIN_HUNDREDTHS <= split['provider_income']
                    and returned + COIN_HUNDREDTHS < split['amount'])
    except ValidationError:
        return False


def verified_purchases(order):
    """Read the individual paid add-ons under the caller's order and money locks."""
    from .addon_payment import verify_order_debit_links, verify_receipt
    from .models import OrderAddonPayment
    from .points_native_addon_refund import credited_amount
    from .precise_addon import original_principal_split

    verify_order_debit_links(order, table_exists=True, lock=True)
    payments = OrderAddonPayment.objects.select_for_update().filter(intent__order=order).select_related(
        'intent__segment__attribution', 'buyer_transaction__wallet').order_by('pk')
    result = []
    for payment in payments:
        verify_receipt(payment)
        split = original_principal_split(payment)
        if not split or payment.handovers.exists():
            raise ValidationError('积分加购付款或履约凭证待核对')
        returned = credited_amount(payment)
        result.append((payment, {**split, 'provider_income': split['provider_income'] - returned}))
    return result
