"""Initialize the currency unit of an owned, unopened store database."""

from django.conf import settings
from django.core.management.base import CommandError
from django.db.models import F

from stores.context import current_store
from stores.db import connection, transaction
from stores.models import Store

from .book_write_gate import WalletBookGateUnavailable, lock_wallet_book_gate
from .models import SystemConfig, Transaction, Wallet, WalletBookPause, WalletBookWriteGate, WALLET_COIN_UNITS_KEY
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS


def _native_flags_enabled():
    return (settings.WALLET_BOOK_WRITE_GATE_ENABLED and settings.WALLET_HUNDREDTHS_API_ENABLED
            and settings.ISOLATED_CONTROL_PLANE)


def new_store_book_intent(alias):
    if (_native_flags_enabled() and alias != 'default'
            and 'mysql' in settings.DATABASES[alias]['ENGINE']):
        return COIN_HUNDREDTHS
    return LEGACY_COIN_UNITS


def _native_contract_ready():
    store = current_store()
    return (_native_flags_enabled() and store is not None and store.database_alias != 'default'
            and connection.alias == store.database_alias and connection.vendor == 'mysql')


def _system_wallet(wallets):
    wallet = wallets.filter(account__isnull=True, is_active=True,
                            user__username=settings.PLATFORM_SYSTEM_USERNAME, user__is_active=False,
                            user__is_staff=False, user__is_superuser=False, user__role='ADMIN').select_related('user').first()
    return wallet if wallet and not wallet.user.has_usable_password() else None


def initialize_wallet_book(expected_units, admin_username):
    """Promote only the zero-balance seed created by the historical migration."""
    from club_accounts.models import ClubAccount
    from engagement.models import PointFundingLot

    configured = SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY)
    if expected_units == LEGACY_COIN_UNITS:
        if configured.exclude(value=str(LEGACY_COIN_UNITS)).exists():
            raise CommandError('本店记账单位和原初始化凭证不一致')
        return
    if expected_units != COIN_HUNDREDTHS or not _native_contract_ready():
        raise CommandError('百分位初始化需要本店独立 MySQL 账本与三端金额契约')
    store = current_store()
    if store.initialized_at is not None or store.status != Store.Status.PROVISIONING:
        raise CommandError('当前门店已完成初始化，不能按新店改变记账单位')

    with transaction.atomic():
        try:
            paused, pause_request_id = lock_wallet_book_gate(exclusive=True)
        except WalletBookGateUnavailable as exc:
            raise CommandError('本店钱包门禁待核对') from exc
        if paused:
            raise CommandError('钱包仍在停写，须先按原请求恢复')
        original = configured.select_for_update().first()
        if original and original.value != str(COIN_HUNDREDTHS):
            raise CommandError('原记账单位已登记，须先核对原初始化凭证')
        pauses = WalletBookPause.objects.all()
        if (pause_request_id or pauses.exists()) and (
                not original or not pauses.filter(pk=pause_request_id).exists()
                or pauses.exclude(resumed_at__gte=F('created_at'), resumed_coin_units=expected_units,
                                  conversion_result__isnull=True).exists()):
            raise CommandError('钱包停写或换算凭证待核对，不能继续新店初始化')
        wallets = Wallet.objects.all()
        system = _system_wallet(wallets)
        if (not system or wallets.exclude(balance=0, frozen_amount=0, total_recharge=0, total_gift=0).exists()
                or Transaction.objects.exists() or PointFundingLot.objects.exists()):
            raise CommandError('新店账本存在资金记录或系统钱包归属异常，须先核对')
        if original:
            # The seed and its unit committed together. Only the original
            # first administrator may have been created since that commit.
            extra = wallets.exclude(pk=system.pk)
            accounts = ClubAccount.objects.all()
            if (wallets.exclude(coin_units_per_coin=COIN_HUNDREDTHS).exists()
                    or extra.exclude(user__username=admin_username).exists()
                    or accounts.exclude(username=admin_username, account_type='STAFF').exists()):
                raise CommandError('原百分位账本与首位管理员凭证不一致')
            return
        if (system.coin_units_per_coin != LEGACY_COIN_UNITS
                or wallets.exclude(pk=system.pk).exists() or ClubAccount.objects.exists()):
            raise CommandError('新店已有钱包或业务账号，须核对原初始化凭证')
        wallets.filter(pk=system.pk).update(coin_units_per_coin=COIN_HUNDREDTHS)
        configured.create(key=WALLET_COIN_UNITS_KEY, value=str(COIN_HUNDREDTHS))


def native_book_opening_ready(expected_units):
    """The opening checklist uses persisted currency facts, without writing."""
    from engagement.models import PointFundingLot

    value = SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).values_list('value', flat=True).first()
    wallets = Wallet.objects.all()
    if value in (None, str(LEGACY_COIN_UNITS)):
        if (expected_units == COIN_HUNDREDTHS or wallets.exclude(coin_units_per_coin=LEGACY_COIN_UNITS).exists()
                or PointFundingLot.objects.exclude(coin_units_per_coin=LEGACY_COIN_UNITS).exists()):
            return False
        return None
    if value != str(COIN_HUNDREDTHS) or not _native_contract_ready():
        return False
    return (_system_wallet(wallets) is not None
            and WalletBookWriteGate.objects.filter(pk=1, paused=False).exists()
            and not wallets.exclude(coin_units_per_coin=COIN_HUNDREDTHS).exists()
            and not PointFundingLot.objects.exclude(coin_units_per_coin=COIN_HUNDREDTHS).exists())
