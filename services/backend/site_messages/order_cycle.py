"""Read recipient cycle only from the order's persisted business facts."""


def recipient_cycle(order, account_id):
    if not account_id:
        return None
    if account_id == order.customer_account_id:
        return order.business_cycle or None
    from orders.models import OrderParticipationSegment, OrderProvider
    cycles = list(OrderProvider.objects.filter(order=order, provider_account_id=account_id)
                  .values_list('provider_business_cycle', flat=True))
    cycles += list(OrderParticipationSegment.objects.filter(attribution__order=order,
        provider_account_id=account_id).values_list('provider_business_cycle', flat=True))
    if order.is_gift_snapshot and account_id == order.provider_account_id:
        from orders.gift_wallet_evidence import gift_recipient_cycle
        cycles.append(gift_recipient_cycle(order))
    if account_id == order.inviter_account_id:
        snapshot = getattr(order, 'referral_cycle_snapshot', None)
        if snapshot and snapshot.inviter_id == account_id:
            cycles.append(snapshot.business_cycle)
        else:
            from orders.gift_wallet_evidence import legacy_immediate_referral_gift
            if account_id != order.provider_account_id or not legacy_immediate_referral_gift(order):
                cycles.append(None)
    if not cycles or any(not cycle for cycle in cycles) or len(set(cycles)) != 1:
        return None
    return cycles[0]
