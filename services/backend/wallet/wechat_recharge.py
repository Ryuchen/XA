"""Original official-account payment terms for a single store's wallet."""
import re
from secrets import token_hex

from club_accounts.models import ClubAccount, WechatIdentity
from engagement.models import RechargePackage
from engagement.recharge_pricing import lock_recharge_packages, recharge_quote
from stores.closure import ClosureError, assert_new_activity_allowed
from stores.context import current_database, current_store
from stores.db import transaction

from .book_write_gate import WalletBookWritePaused, admit_wallet_write
from .money import LEGACY_COIN_UNITS, coin_amount_limit
from .services import DERIVED_KEY_PREFIX
from .wechat_recharge_models import WeChatRechargeIntent


class RechargeIntentConflict(ValueError):
    pass


def _validate_request(account, appid, mchid, amount_fen, key):
    if (not current_store() or not account.pk or account._state.db != current_database()
            or account.account_type != ClubAccount.AccountType.BOSS
            or not isinstance(appid, str) or not re.fullmatch(r'wx[A-Za-z0-9_-]{1,30}', appid)
            or not isinstance(mchid, str) or not re.fullmatch(r'[0-9]{6,32}', mchid)
            or type(amount_fen) is not int or not 0 < amount_fen <= coin_amount_limit(LEGACY_COIN_UNITS)
            or not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', key)
            or key.startswith(DERIVED_KEY_PREFIX)):
        raise RechargeIntentConflict('充值门店、付款账号、金额或原请求号待核对')


def _existing_recharge(account, key, appid, mchid, amount_fen):
    original = WeChatRechargeIntent.objects.filter(buyer_id=account.pk, client_request_id=key).first()
    if original and (original.buyer_cycle, original.appid, original.mchid, original.amount_fen) != (
            account.business_cycle, appid, mchid, amount_fen):
        raise RechargeIntentConflict('充值编号已用于其他金额、收款商户或账号周期')
    return original


def prepare_recharge(account, *, appid, mchid, amount_fen, client_request_id):
    """Save payable cash and benefits using the original buyer and request."""
    _validate_request(account, appid, mchid, amount_fen, client_request_id)
    buyers = ClubAccount.objects.filter(pk=account.pk, account_type=ClubAccount.AccountType.BOSS, can_login=True,
        is_active=True, license_membership_active=True, business_cycle=account.business_cycle)
    args = (client_request_id, appid, mchid, amount_fen)
    if buyers.exists() and (original := _existing_recharge(account, *args)):
        return original
    try:
        assert_new_activity_allowed(current_store())
        with transaction.atomic():
            admit_wallet_write()
            lock_recharge_packages()
            buyer = buyers.select_for_update().first()
            if not buyer:
                raise RechargeIntentConflict('老板账号仍需核对原在店周期')
            if original := _existing_recharge(buyer, *args):
                return original
            identities = list(WechatIdentity.objects.filter(
                account=buyer, channel='OFFICIAL_H5', appid=appid).order_by('pk')[:2])
            if len(identities) != 1 or not identities[0].openid:
                raise RechargeIntentConflict('请先完成本店公众号微信身份绑定')
            # One legacy tenth of a coin per RMB fen, independent of wallet cutover.
            quote = recharge_quote(amount_fen)
            if amount_fen + quote['gift_amount'] > coin_amount_limit(LEGACY_COIN_UNITS):
                raise RechargeIntentConflict('本金与赠送合计超出账本范围')
            rate = RechargePackage.objects.filter(active=True, amount__lte=amount_fen).order_by(
                '-amount').values_list('points_rate', flat=True).first()
            if rate is not None and not 100 <= rate <= 1000:
                raise RechargeIntentConflict('充值档位积分倍率待核对')
            return WeChatRechargeIntent.objects.create(
                buyer=buyer, buyer_cycle=buyer.business_cycle, client_request_id=client_request_id,
                merchant_order_no='RC' + token_hex(15), mchid=mchid, appid=appid, openid=identities[0].openid,
                amount_fen=amount_fen, recharge_quote=quote, points_rate=100 if rate is None else rate)
    except (ClosureError, WalletBookWritePaused):
        if buyers.exists() and (original := _existing_recharge(account, *args)):
            return original
        raise
