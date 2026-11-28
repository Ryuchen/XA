"""Payment-time evidence for a directly selected fixed-commission seat."""
from django.conf import settings
from django.utils.dateparse import parse_datetime

from wallet.deposit_amounts import precise_cash_deposit_ready
from wallet.models import COMMISSION_RATE_KEY, SystemConfig, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .commission import FIXED_KEY, TYPE_KEY, global_config, resolve, snapshot
from .pricing import PricingError
from .purchase_benefits import is_experience
from .settlement import SettlementError, compute_provider_income


def entitlement(data, payer, profiles):
    """Check the supported quote shape using original store-coin terms."""
    service = data['service']
    spec = data['commission_spec']
    if (payer.account_type != 'BOSS' or settings.ORDER_SETTLEMENT_MODE != 'REPORT_APPROVAL'
            or spec.get('commission_type') != 'FIXED'
            or data['commission_snapshot']['commission_source'] not in ('service', 'global')
            or not data['provider'] or data['required_provider_count'] != 1 or len(profiles) != 1
            or service.room_enabled or service.is_addon or is_experience(service)
            or not 0 < data['amount'] == data['original_amount']
            or any(data.get(name) for name in ('boss_discount', 'promo_discount', 'coupon_discount', 'user_coupon',
                'promotion', 'inviter', 'inviter_account', 'inviter_commission_rate', 'personal_game_snapshots',
                'commission_allocation_pending', 'gift_balance_amount', 'compensation_balance_amount'))
            or not precise_cash_deposit_ready(profiles[0])):
        return None
    profile = profiles[0]
    if profile.account_id != data['provider_accounts'][0].pk or profile.user_id != data['provider'].pk:
        return None
    wallets = Wallet.objects.filter(coin_units_per_coin=COIN_HUNDREDTHS, is_active=True)
    if (not wallets.filter(account_id=profile.account_id, user_id=profile.user_id).exists()
            or not wallets.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME).exists()):
        return None
    return compute_provider_income(convert_coin_units(data['amount'], LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
        commission_type='FIXED', commission_fixed=convert_coin_units(
            spec['commission_fixed'], LEGACY_COIN_UNITS, COIN_HUNDREDTHS))


def lock_rule(data, service, profile):
    """Derive the rule again while configuration and the assigned profile are locked."""
    rows = {}
    for key in (TYPE_KEY, FIXED_KEY, COMMISSION_RATE_KEY):
        row = SystemConfig.objects.select_for_update().filter(key=key).first()
        if row:
            rows[key] = row
    rules = global_config(values={key: row.value for key, row in rows.items()})
    try:
        plan = resolve(service, data['amount'], profile=profile, global_rules=rules,
                       global_rate=rules['commission_rate'])
    except PricingError as exc:
        raise SettlementError(str(exc)) from exc
    original_mode = data['commission_spec'].get('commission_type', 'PERCENT')
    if original_mode != 'FIXED' and plan['commission_type'] != 'FIXED':
        return None
    if snapshot(plan) != data['commission_snapshot'] or plan['commission_rate'] != 0:
        raise SettlementError('固定抽成规则已变化，请重新确认订单')
    source = plan['commission_source']
    if source == 'service':
        record, configured = service, service.commission_fixed
    elif source == 'global' and FIXED_KEY in rows:
        record, configured = rows[FIXED_KEY], rules['commission_fixed']
    else:
        raise SettlementError('缺少固定抽成配置凭证')
    return rule_snapshot(source, record, configured)


def rule_snapshot(source, record, configured):
    rule = {'version': 1, 'source': source, 'record_id': record.pk,
            'configured_at': record.updated_at.isoformat(), 'configured_amount': configured}
    if source == 'promotion':
        rule.update(starts_at=record.start_at.isoformat(), ends_at=record.end_at.isoformat())
    return rule


def verified_fee(order, rule, *, source, original_price, observed_at):
    """Read the frozen rule without looking up mutable catalog configuration."""
    fields = {'version', 'source', 'record_id', 'configured_at', 'configured_amount'}
    if source == 'promotion':
        fields.update(('starts_at', 'ends_at'))
    if (not isinstance(rule, dict) or set(rule) != fields
            or type(rule['version']) is not int or rule['version'] != 1
            or source not in ('service', 'global', 'promotion') or rule['source'] != source
            or type(rule['record_id']) is not int or rule['record_id'] < 1
            or (source == 'service' and rule['record_id'] != order.service_id)
            or type(rule['configured_amount']) is not int or rule['configured_amount'] < 0):
        raise SettlementError('固定抽成原规则快照待核对')
    time_keys = ('configured_at', 'starts_at', 'ends_at') if source == 'promotion' else ('configured_at',)
    try:
        times = {key: parse_datetime(rule[key]) for key in time_keys}
    except (TypeError, ValueError):
        times = {}
    if (not times or any(not at or at.utcoffset() is None for at in times.values())
            or times['configured_at'] > observed_at):
        raise SettlementError('固定抽成原配置生效时间待核对')
    if source == 'promotion' and not times['starts_at'] <= observed_at <= times['ends_at']:
        raise SettlementError('固定抽成活动在接替时已失效')
    return min(rule['configured_amount'], original_price)


def verify_default_sources(order, payment):
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from rest_framework.exceptions import ValidationError
    try:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        rows = verified_sources(order, snapshot, lock=False)
    except ValidationError as exc:
        raise SettlementError('固定抽成的原本金来源待核对') from exc
    if snapshot.coin_units_per_coin != COIN_HUNDREDTHS or any(
            row.kind != 'PREPAID' or row.refunded_amount for row in rows):
        raise SettlementError('固定抽成的原付款须全部来自未退款本金')


def verify_rule(order, row, share, payment):
    from .models import OrderStatusLog, Reservation
    fee = verified_fee(order, share.fixed_rule, source=order.commission_source,
                       original_price=row.settlement_base, observed_at=payment.created_at)
    if (order.commission_source not in ('service', 'global') or fee != row.commission_fixed
            or not order.customer_account_id or order.customer_account.account_type != 'BOSS'
            or order.required_provider_count != 1 or order.commission_type != 'FIXED' or order.commission_rate
            or order.commission_fixed != row.commission_fixed or order.provider_income != row.provider_income
            or order.shop_income != row.commission_fixed or row.commission_rate
            or row.provider_income != row.settlement_base - row.commission_fixed
            or order.room_required_snapshot or order.requires_boss_selection
            or order.boss_discount or order.promo_discount or order.coupon_discount
            or Reservation.objects.filter(order=order).exists()
            or not order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN, operator_account_id=order.customer_account_id,
                from_status=order.Status.PENDING, to_status=order.Status.GRABBED, reason='老板指定陪玩').exists()):
        raise SettlementError('固定抽成的原规则、分账或指定席位待核对')
