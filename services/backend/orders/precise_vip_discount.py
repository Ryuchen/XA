"""Frozen VIP price and original provider share for a precise principal payment."""
from django.core import signing
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .settlement import SettlementError, compute_provider_income


_SALT = 'orders.precise-vip-price.v1'


def _terms(order, payment, assignment, boss_type_id, rate, *, returned=0):
    from .models import OrderStatusLog

    store = current_store()
    if (not store or order._state.db != store.database_alias
            or type(boss_type_id) is not int or boss_type_id <= 0 or type(rate) is not int or not 0 < rate < 100
            or order.required_provider_count != 1 or order.funding_terms is not None or order.promo_discount
            or order.coupon_discount or order.promotion_id or not order.boss_discount or hasattr(order, 'reservation')
            or payment.coin_units_per_coin != COIN_HUNDREDTHS or payment.order_id != order.pk
            or payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id
            or order.original_amount != order.unit_price_snapshot * order.game_rounds
            or order.amount != order.original_amount * rate // 100
            or order.amount != order.original_amount - order.boss_discount
            or assignment.commission_type != 'PERCENT' or assignment.order_id != order.pk
            or not order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN,
                operator_account_id=order.customer_account_id, reason='老板指定陪玩').exists()):
        raise SettlementError('会员折扣订单的原价格、陪玩或付款待核对')
    original = convert_coin_units(order.original_amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    provider = compute_provider_income(original, assignment.commission_type, assignment.commission_rate)
    if paid < provider:
        raise SettlementError('会员折扣超过本单门店抽成，原本金不足以覆盖陪玩收益')
    try:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        sources = verified_sources(order, snapshot, lock=False)
    except ValidationError as exc:
        raise SettlementError('会员折扣订单的原本金待核对') from exc
    if (snapshot.coin_units_per_coin != COIN_HUNDREDTHS or not snapshot.vip_enabled
            or any(row.kind != 'PREPAID' for row in sources)
            or sum(row.refunded_amount for row in sources) != returned):
        raise SettlementError('会员折扣订单的原本金待核对')
    return {'version': 1, 'store': store.slug, 'payment_id': payment.pk, 'buyer_account_id': order.customer_account_id,
            'boss_type_id': boss_type_id, 'rate': rate, 'original_coin_hundredths': original,
            'paid_coin_hundredths': paid, 'assignment_id': assignment.pk,
            'provider_account_id': assignment.provider_account_id, 'commission_rate': assignment.commission_rate,
            'provider_coin_hundredths': provider, 'shop_coin_hundredths': paid - provider}


def capture_terms(order, payment, assignment):
    from club_accounts.models import ClubAccount
    from users.models import BossType
    from wallet.models import get_platform_wallet
    from wallet.services import WalletAddressingError, get_wallet

    # The purchase already holds the account and membership pricing locks.
    buyer = ClubAccount.objects.select_for_update().get(pk=order.customer_account_id)
    boss_type = BossType.objects.select_for_update().filter(pk=buyer.boss_type_id, is_active=True).first()
    if boss_type is None:
        raise SettlementError('会员折扣的原等级待核对')
    terms = _terms(order, payment, assignment, boss_type.pk, boss_type.discount_rate)
    try:
        recipient = get_wallet(account_id=assignment.provider_account_id, user_id=assignment.provider_id,
                               for_update=True, create=False, bind_missing=False)
        shop = get_platform_wallet(for_update=True)
    except WalletAddressingError as exc:
        raise SettlementError('会员折扣的收款钱包待核对') from exc
    if any(not wallet or not wallet.is_active or wallet.coin_units_per_coin != COIN_HUNDREDTHS
           or wallet.balance + amount > coin_amount_limit(COIN_HUNDREDTHS) for wallet, amount in (
               (recipient, terms['provider_coin_hundredths']), (shop, terms['shop_coin_hundredths']))):
        raise SettlementError('会员折扣的收款钱包单位或余额待核对')
    return {**terms, 'signature': signing.dumps(terms, salt=_SALT, compress=True)}


def verify_terms(order, plan, assignments, *, returned=0):
    saved = plan.vip_discount_terms
    if len(assignments) != 1 or not isinstance(saved, dict) or not isinstance(saved.get('signature'), str):
        raise SettlementError('会员折扣的原分账条款待核对')
    try:
        original = signing.loads(saved['signature'], salt=_SALT)
    except signing.BadSignature as exc:
        raise SettlementError('会员折扣的原分账签名待核对') from exc
    expected = _terms(order, plan.payment, assignments[0], saved.get('boss_type_id'), saved.get('rate'), returned=returned)
    if original != expected or saved != {**expected, 'signature': saved['signature']}:
        raise SettlementError('会员折扣的原分账条款待核对')
    if plan.shop_income != expected['shop_coin_hundredths']:
        raise SettlementError('会员折扣的门店原应收待核对')
    return expected


def fee_proof_required(order, payment):
    if payment.coin_units_per_coin == COIN_HUNDREDTHS and order.boss_discount:
        return True
    plan = getattr(order, 'precise_settlement', None)
    return bool(plan and plan.vip_discount_terms is not None)


def verify_fee_settlement(order, payment, settled_at):
    from .precise_settlement import verify_plan

    plan = getattr(order, 'precise_settlement', None)
    if not plan or plan.payment_id != payment.pk or plan.vip_discount_terms is None or plan.finalized_at != settled_at:
        raise ValueError('会员折扣订单的原分账凭证待核对')
    verify_plan(order, plan, list(order.providers.order_by('pk')))
