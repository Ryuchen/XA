"""Read the exact committed wallet split of a gift without changing its receipt."""
from dataclasses import dataclass

from django.conf import settings
from django.db.models import Exists, OuterRef, Prefetch, Q

from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .settlement import compute_split


@dataclass(frozen=True)
class GiftWalletEvidence:
    payment: Transaction
    income: Transaction
    shop: Transaction | None


def gift_wallet_units(order):
    snapshot = order.gift_points_snapshot
    return snapshot.get('coin_units_per_coin', LEGACY_COIN_UNITS) if isinstance(snapshot, dict) else LEGACY_COIN_UNITS


def gift_has_precise_flow():
    return Exists(Transaction.objects.filter(order_id=OuterRef('pk'), coin_units_per_coin=COIN_HUNDREDTHS,
        tx_type__in=[Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME]))


def gift_uses_precise_wallet(order):
    snapshot = order.gift_points_snapshot
    if isinstance(snapshot, dict) and 'coin_units_per_coin' in snapshot:
        return True
    if hasattr(order, '_display_entries'):
        return any(row['coin_units_per_coin'] == COIN_HUNDREDTHS and row['tx_type'] in ('GIFT', 'SHOP_INCOME')
                   for row in order._display_entries)
    return order.transactions.filter(tx_type__in=[Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME],
                                     coin_units_per_coin=COIN_HUNDREDTHS).exists()


def with_gift_ledger_evidence(orders):
    """Fetch source and journal proof in chunks when verifying a history list."""
    from engagement.models import OrderPointAllocation
    from .models import OrderRefund
    return orders.annotate(gift_has_refund=Exists(OrderRefund.objects.filter(order_id=OuterRef('pk')))).prefetch_related(
        Prefetch('transactions', queryset=_gift_flows(Transaction.objects.all()), to_attr='_gift_wallet_flows'),
        Prefetch('point_allocations', queryset=OrderPointAllocation.objects.select_related('lot'), to_attr='_gift_wallet_sources'),
        Prefetch('refund_records', queryset=OrderRefund.objects.select_related('customer_transaction'), to_attr='_gift_wallet_refunds'),
    )


def _gift_flows(transactions):
    return transactions.filter(Q(tx_type__in=[
        Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME, Transaction.TxType.REFUND, Transaction.TxType.INCOME,
        Transaction.TxType.EARNINGS_RELEASE, Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME,
    ]) | Q(reversal_of__isnull=False)).select_related('wallet__user').annotate(
        gift_reversed=Exists(Transaction.objects.filter(reversal_of_id=OuterRef('pk')))).order_by('pk')


def precise_gift_posting(order, *, draft_refund_id=None, posted_refund=None):
    """Only the precise gift writer opts into this evidence."""
    units = gift_wallet_units(order)
    if (type(units) is not int or units != COIN_HUNDREDTHS or not order.is_gift_snapshot or order.amount <= 0
            or order.amount != order.original_amount or type(order.unit_price_snapshot) is not int
            or order.amount != order.unit_price_snapshot * order.game_rounds
            or (order.status, order.payment_status) != (
                (order.Status.CANCELLED, order.PaymentStatus.REFUNDED) if posted_refund
                else (order.Status.COMPLETED, order.PaymentStatus.PAID))
            or not order.customer_account_id or not order.provider_account_id or not order.gift_provider_business_cycle
            or order.inviter_commission or not order.completed_at or order.settled_at != order.completed_at
            or any(type(hours) is not int or hours < 0 for hours in (order.gift_aftersale_hours, order.gift_freeze_hours))):
        return None
    if posted_refund:
        refunds = getattr(order, '_gift_wallet_refunds', None)
        if refunds is None:
            refunds = list(order.refund_records.all()[:2])
        if posted_refund.order_id != order.pk or [row.pk for row in refunds] != [posted_refund.pk]:
            return None
    else:
        has_refund = (order.gift_has_refund if hasattr(order, 'gift_has_refund') and not draft_refund_id
                      else order.refund_records.exclude(pk=draft_refund_id).exists())
        if has_refund:
            return None
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    flows = getattr(order, '_gift_wallet_flows', None)
    if flows is None:
        flows = list(_gift_flows(order.transactions.all()))
    reversal_ids = set(posted_refund.recovery_lines.values_list('reversal_transaction_id', flat=True)) if posted_refund else set()
    if any(row.status == Transaction.Status.SUCCESS and (
            (row.reversal_of_id and row.pk not in reversal_ids) or row.tx_type == Transaction.TxType.INCOME
            or (posted_refund and row.tx_type in (Transaction.TxType.EARNINGS_RELEASE, Transaction.TxType.DEPOSIT,
                                                  Transaction.TxType.DEPOSIT_INCOME))
            or (row.tx_type == Transaction.TxType.REFUND and
                (not posted_refund or row.pk != posted_refund.customer_transaction_id))) for row in flows):
        return None
    sources = getattr(order, '_gift_wallet_sources', None)
    if sources is None:
        sources = list(order.point_allocations.select_related('lot'))
    if (not sources or sum(row.amount for row in sources) != paid
            or any(row.lot.account_id != order.customer_account_id or row.amount <= 0
                   or row.refunded_amount != (row.amount if posted_refund else 0)
                   or row.released != bool(posted_refund)
                   or row.lot.kind not in ('PREPAID', 'RECHARGE') or row.source_gift_amount not in (0, None)
                   or (row.lot.kind == 'RECHARGE' and row.source_gift_amount is None) for row in sources)):
        return None
    split = compute_split(paid, order.commission_rate)
    flows = [row for row in flows if not row.reversal_of_id and row.tx_type in (
        Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME)]
    if len(flows) != (3 if split.shop_income else 2):
        return None
    payment, income, *shop_rows = flows
    shop = shop_rows[0] if shop_rows else None
    if (not _matches(payment, Transaction.TxType.GIFT, -paid, order.customer_account_id, order.customer_id)
            or not _matches(income, Transaction.TxType.GIFT, split.provider_income, order.provider_account_id,
                            order.provider_id, reversed=bool(posted_refund))):
        return None
    if shop and (not _matches(shop, Transaction.TxType.SHOP_INCOME, split.shop_income, None, shop.wallet.user_id,
                              reversed=bool(posted_refund))
                 or not shop.wallet.user_id or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME):
        return None
    return GiftWalletEvidence(payment, income, shop)


def precise_gift_history(order):
    if order.payment_status != order.PaymentStatus.REFUNDED:
        return precise_gift_posting(order)
    refunds = getattr(order, '_gift_wallet_refunds', None)
    if refunds is None:
        refunds = list(order.refund_records.select_related('customer_transaction')[:2])
    if len(refunds) != 1:
        return None
    from .precise_gift_refunds import posted_gift_refund
    return posted_gift_refund(order, refunds[0])


def _matches(entry, kind, amount, account_id, user_id, *, reversed=False):
    return (entry.tx_type == kind and entry.status == Transaction.Status.SUCCESS
            and entry.amount == amount and entry.coin_units_per_coin == COIN_HUNDREDTHS
            and entry.wallet.account_id == account_id and entry.wallet.user_id == user_id
            and entry.balance_before + entry.amount == entry.balance_after
            and not entry.reversal_of_id and entry.gift_reversed == reversed)
