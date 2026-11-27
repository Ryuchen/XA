"""Funding and ledger evidence for direct safety-box subsidy shares."""
from django.conf import settings

from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


def subsidy_postings(order):
    return order.transactions.exclude(tx_type=Transaction.TxType.PAY)


def precise_legacy_subsidy_supported(order, share):
    """Identify an original single-provider zero payment at legacy precision."""
    from coupons.models import UserCoupon
    from .direct_payment_models import DirectPaymentIntent
    from .models import OrderOriginalShareTransfer, OrderPrestartHandoff, OrderSegmentFinancialCoverage, Reservation
    from .settlement import SettlementError
    from .subsidy_segment_capture import verify_entry_capture

    assignment, subsidy = share.assignment, share.subsidy
    if (order.status != order.Status.COMPLETED or order.payment_status != order.PaymentStatus.PAID
            or order.required_provider_count != 1 or order.amount != 0 or share.retained_amount
            or subsidy.order_id != order.pk or subsidy.basis != order.original_amount
            or assignment.order_id != order.pk or assignment.released_at
            or not order.provider_account_id or assignment.provider_id != order.provider_id
            or assignment.provider_account_id != order.provider_account_id
            or order.providers.exclude(pk=assignment.pk).exists() or order.refund_records.exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or Reservation.objects.filter(order=order).exists()
            or DirectPaymentIntent.objects.filter(order=order).exists()):
        return False
    if not OrderSegmentFinancialCoverage.objects.filter(attribution__order=order, source='PLATFORM_SUBSIDY').exists():
        return False
    try:
        verify_entry_capture(order, [share])
    except SettlementError:
        return False
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if len(payments) != 1:
        return False
    payment = payments[0]
    if (payment.coin_units_per_coin != LEGACY_COIN_UNITS or payment.status != Transaction.Status.SUCCESS
            or payment.amount or payment.balance_before != payment.balance_after
            or payment.wallet.user_id != order.customer_id or payment.wallet.account_id != order.customer_account_id
            or payment.reversal_of_id or payment.reversals.exists()):
        return False
    return UserCoupon.objects.filter(
        pk=subsidy.coupon_id_snapshot, order=order, account_id=order.customer_account_id,
        business_cycle=order.business_cycle, status=UserCoupon.Status.USED, used_at__isnull=False,
        coupon__scope='SAFE_BOX', coupon__discount_type='RATE', coupon__discount_rate=0,
        coupon__grant_key__startswith=f'vip-safe:{order.customer_account_id}:{order.business_cycle}:',
    ).exists()


def verified_subsidy_wallet_pair(share, *, order=None, allow_legacy_expense_reversal=False):
    """Return the two postings once their amount, unit and owners agree."""
    income, expense = share.income_transaction, share.expense_transaction
    assignment = share.assignment
    if (not income or not expense or not share.amount or not share.paid_at or not assignment.settled_at
            or assignment.order_id != share.subsidy.order_id or income.order_id != assignment.order_id
            or expense.order_id != assignment.order_id or income.coin_units_per_coin != expense.coin_units_per_coin
            or income.tx_type != Transaction.TxType.INCOME or expense.tx_type != Transaction.TxType.SUBSIDY_EXPENSE
            or income.status != Transaction.Status.SUCCESS or expense.status != Transaction.Status.SUCCESS
            or income.wallet.user_id != assignment.provider_id or income.wallet.account_id != assignment.provider_account_id
            or not expense.wallet.user_id or expense.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or income.balance_after != income.balance_before + income.amount
            or expense.balance_after != expense.balance_before + expense.amount
            or income.reversal_of_id or expense.reversal_of_id or income.reversals.exists()):
        return None
    units = income.coin_units_per_coin
    if (share.payout_coin_units_per_coin or LEGACY_COIN_UNITS) != units:
        return None
    expected = convert_coin_units(share.amount, LEGACY_COIN_UNITS, units)
    if income.amount != expected or expense.amount != -expected:
        return None
    if units == COIN_HUNDREDTHS:
        order = order or share.subsidy.order
        if (expense.wallet.account_id or assignment.settled_at != share.paid_at
                or not precise_legacy_subsidy_supported(order, share)
                or subsidy_postings(order).exclude(pk__in=[income.pk, expense.pk]).exists()):
            return None
        from .settlement import SettlementError
        from .subsidies import _share_ready, _verify_direct_clock_history
        from wallet.settlement_clocks import require_clock
        try:
            if not _share_ready(order, assignment, now=share.paid_at):
                return None
            _verify_direct_clock_history(order, share.subsidy, [share], require_clock())
        except SettlementError:
            return None
    if (units == COIN_HUNDREDTHS or not allow_legacy_expense_reversal) and expense.reversals.exists():
        return None
    return income, expense
