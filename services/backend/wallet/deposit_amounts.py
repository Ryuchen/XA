from django.db.models import Q, Sum

from .models import Transaction
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


def deposit_amounts(profile, units):
    required = convert_coin_units(profile.effective_deposit_required, LEGACY_COIN_UNITS, units)
    paid = convert_coin_units(profile.deposit_paid_hundredths, COIN_HUNDREDTHS, units)
    return {'deposit_required': required, 'deposit_paid': paid, 'deposit_remaining': max(required - paid, 0),
            **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {})}


def precise_cash_deposit_ready(profile):
    """Confirm a cash-deposit profile requires no refund recovery."""
    from .models import RefundDepositDeficit, RefundDepositRecoveryPermit
    if (not profile or not profile.account_id or profile.deposit_mode != 'CASH'
            or deposit_amounts(profile, COIN_HUNDREDTHS)['deposit_remaining']):
        return False
    owner = Q(profile_id=profile.pk) | Q(account_id=profile.account_id)
    return (not RefundDepositDeficit.objects.filter(owner, remaining__gt=0).exists()
            and not RefundDepositRecoveryPermit.objects.filter(owner, closed_at__isnull=True).exists())


def deposit_pool_balance(store_wallet):
    """Count only the store's deposit liability, using each transaction's own unit."""
    amounts = (Transaction.objects.filter(wallet=store_wallet, tx_type=Transaction.TxType.DEPOSIT_INCOME,
                status=Transaction.Status.SUCCESS).order_by().values('coin_units_per_coin').annotate(total=Sum('amount')))
    return sum(convert_coin_units(row['total'], row['coin_units_per_coin'], store_wallet.coin_units_per_coin)
               for row in amounts)
