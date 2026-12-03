"""Verify the assigned payee on a card order after pre-start replacement."""
from club_accounts.models import ClubAccount

from .models import Order, OrderStatusLog
from .prestart_handoff import _snapshot
from .settlement import SettlementError, compute_provider_income


def _share_matches(snapshot, assignment, amount):
    if not isinstance(snapshot, dict) or assignment is None:
        return False
    if 'provider_business_cycle' in snapshot:
        cycle = snapshot['provider_business_cycle']
        if type(cycle) is not int or cycle <= 0 or cycle != assignment.provider_business_cycle:
            return False
    rate = snapshot.get('commission_rate')
    return (snapshot.get('provider_account_id') == assignment.provider_account_id
            and snapshot.get('settlement_base') == amount
            and snapshot.get('commission_type') == 'PERCENT' and snapshot.get('commission_fixed') == 0
            and type(rate) is int and 0 <= rate <= 100
            and snapshot.get('provider_income') == compute_provider_income(amount, commission_rate=rate)
            and 'subsidy_amount' not in snapshot)


def verified_card_service_assignment(order, payment, assignments):
    """Caller holds the tenant order and money locks as well as assignment rows."""
    transfers = order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER)
    if (len(assignments) == 1 and not assignments[0].released_at and not transfers.exists()
            and not order.prestart_handoffs.exists() and not order.transfer_limit_seats.exists()):
        return assignments[0]

    error = '店存卡服务前改派原分账待核对'
    if order.amount != order.original_amount or not order.in_service_at:
        raise SettlementError(error)
    handoffs = list(order.prestart_handoffs.select_for_update().order_by('pk')[:3])
    logs = list(transfers.select_for_update().order_by('pk')[:3])
    seats = list(order.transfer_limit_seats.select_for_update().order_by('slot')[:2])
    if not 1 <= len(handoffs) <= 2 or len(logs) != len(handoffs) or len(seats) != 1:
        raise SettlementError(error)
    seat = seats[0]
    events = list(seat.events.select_for_update().order_by('sequence'))
    by_account = {row.provider_account_id: row for row in assignments}
    initial = by_account.get(seat.initial_account_id)
    current = by_account.get(seat.current_account_id)
    result = payment.request.response['data']
    original_provider = result.get('provider')
    if (seat.slot != 1 or seat.transfer_count != len(handoffs) or len(events) != len(handoffs)
            or not initial or not current or not isinstance(original_provider, dict)
            or (original_provider.get('id'), original_provider.get('account_id'))
                != (initial.provider_id, initial.provider_account_id)
            or (current.provider_id, current.provider_account_id) != (order.provider_id, order.provider_account_id)
            or current.released_at or not current.provider_business_cycle
            or not ClubAccount.objects.filter(pk=current.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
                                             business_cycle=current.provider_business_cycle).exists()):
        raise SettlementError(error)

    account_id = seat.initial_account_id
    participants = {account_id}
    prior = handoffs[0].old_snapshot
    if (not _share_matches(prior, initial, order.amount)
            or (result.get('commission_type'), result.get('commission_rate'), result.get('expected_income'))
                != (prior['commission_type'], prior['commission_rate'], prior['provider_income'])):
        raise SettlementError(error)
    previous_at = payment.created_at
    current_share = _snapshot(current)
    for sequence, (event, handoff, log) in enumerate(zip(events, handoffs, logs), start=1):
        next_account = handoff.new_provider_id
        reason = f'服务前更换陪玩：{account_id}→{next_account}；{handoff.reason}'[:255]
        if ((event.sequence, event.old_account_id, event.new_account_id) != (sequence, account_id, next_account)
                or handoff.old_provider_id != account_id or next_account == account_id
                or (log.operator_account_id, log.from_status, log.to_status, log.reason)
                    != (handoff.operator_id, Order.Status.GRABBED, Order.Status.GRABBED, reason)
                or not previous_at <= event.created_at <= handoff.created_at <= log.created_at <= order.in_service_at
                or not _share_matches(handoff.old_snapshot, by_account.get(account_id), order.amount)
                or any(handoff.old_snapshot.get(key) != value for key, value in prior.items())
                or not _share_matches(handoff.new_snapshot, by_account.get(next_account), order.amount)):
            raise SettlementError(error)
        prior = {key: handoff.new_snapshot.get(key) for key in current_share}
        previous_at = log.created_at
        account_id = next_account
        participants.add(account_id)

    if (account_id != current.provider_account_id or set(by_account) != participants or prior != current_share
            or any(row is not current and (not row.released_at or row.released_at > order.in_service_at
                   or row.settled_at or row.settlement_base or row.provider_income or row.commission_fixed)
                   for row in assignments)
            or order.provider_reports.exclude(provider_id=current.provider_id,
                provider_account_id=account_id, amount=current.settlement_base, payout_amount=current.provider_income,
                commission_rate=current.commission_rate).exists()
            or order.transactions.filter(tx_type='INCOME').exclude(wallet__user_id=current.provider_id,
                                                                  wallet__account_id=account_id).exists()):
        raise SettlementError(error)
    return current
