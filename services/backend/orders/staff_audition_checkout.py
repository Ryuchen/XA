"""Bind an exact in-store wallet quote to the boss's own authorization."""
from dataclasses import asdict
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from rest_framework.exceptions import ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from engagement.funding_wallet import funding_quote, parse_funding_selection
from wallet.models import Wallet

from .models import StaffAuditionCandidate
from .purchase_benefits import is_experience, prepare_purchase
from .staff_auditions import AuditionConflict, recording_is_current, store_now, verify_candidate


QUOTE_SALT = 'xa.staff-audition.wallet-quote.v1'


def terms(service):
    return {
        'name': service.name, 'price': service.price, 'price_unit': service.price_unit,
        'service_type': service.service_type, 'purchase_mode': service.purchase_mode,
        'billing_provider_count': service.billing_provider_count,
        'fulfillment_provider_count': service.fulfillment_provider_count,
        'game_category': service.game_category_id, 'gameplay': service.gameplay_id,
        'platform': service.platform, 'security_level': service.security_level,
        'provider_kind': service.provider_kind, 'provider_grade': service.provider_grade,
        'required_level': service.required_level_id, 'service_category': service.service_category_id,
        'allows_discount_coupons': service.allows_discount_coupons, 'room_enabled': service.room_enabled,
    }


def verify_service(audition, service):
    if not service.is_active or terms(service) != audition.terms:
        raise AuditionConflict('服务条款已变化，请重新发起委托')


def quote_values(pricing, promotion, coupon, gift, compensation):
    return {**asdict(pricing), 'promotion_id': getattr(promotion, 'pk', None),
            'coupon_id': getattr(coupon, 'pk', None), 'gift_balance_amount': gift,
            'compensation_balance_amount': compensation, 'payment_method': 'WALLET'}


def make_quote(audition, candidate, options):
    from .discount_selection import preview_selected_discount
    from .pricing import DiscountResult

    verify_service(audition, audition.service)
    verify_candidate(audition, candidate)
    service, boss = audition.service, audition.boss
    count = audition.details['game_rounds']
    token = options.get('discount_selection_token')
    coupon_id = options.get('user_coupon_id')
    if getattr(settings, 'DISCOUNT_COMBINATIONS_PAYMENT_ENABLED', False) and not is_experience(service):
        if not token or coupon_id:
            raise ValidationError('请先读取并确认有效的优惠组合')
        selected, promotion, coupon = preview_selected_discount(boss, service, count, token)
        pricing = DiscountResult(selected.original_amount, selected.boss_discount, selected.promo_discount,
                                 selected.coupon_discount, selected.amount)
    else:
        if token:
            raise ValidationError('优惠组合付款暂未开放')
        pricing, promotion, coupon = prepare_purchase(boss, service, count, coupon_id)
    gift, compensation = parse_funding_selection(options)
    wallet = Wallet.objects.filter(account=boss).first()
    if wallet is None or not wallet.is_active or not funding_quote(wallet, pricing.amount, gift,
                                                                  compensation)['balance_sufficient']:
        raise AuditionConflict('所选钱包资金余额不足，请重新核对')
    return quote_values(pricing, promotion, coupon, gift, compensation)


def signed_quote(audition, candidate, options):
    from stores.context import current_store

    quote = make_quote(audition, candidate, options)
    payload = {'store': current_store().slug, 'audition_id': audition.pk, 'candidate_id': candidate.pk,
               'boss_id': audition.boss_id, 'boss_cycle': audition.boss_cycle, 'options': options, 'quote': quote}
    return quote, signing.dumps(payload, salt=QUOTE_SALT, compress=True)


def read_quote(audition, token):
    from stores.context import current_store

    try:
        payload = signing.loads(token, salt=QUOTE_SALT)
    except signing.BadSignature as exc:
        raise AuditionConflict('试音报价无效，请重新获取') from exc
    if (payload['store'], payload['audition_id'], payload['boss_id'], payload['boss_cycle']) != (
            current_store().slug, audition.pk, audition.boss_id, audition.boss_cycle):
        raise AuditionConflict('试音报价与本次委托不匹配')
    candidate = StaffAuditionCandidate.objects.filter(audition=audition, pk=payload['candidate_id']).first()
    if candidate is None or make_quote(audition, candidate, payload['options']) != payload['quote']:
        raise AuditionConflict('人选、价格或优惠已变化，请重新获取并确认报价')
    return candidate, {'options': payload['options'], 'quote': payload['quote']}


class ConfirmedAuditionPayment:
    """Internal authority built from the locked audition and its current confirmation."""

    def __init__(self, audition, confirmation):
        self.audition = audition
        self.confirmation = confirmation

    def request(self, staff_request, execution_id):
        audition = self.audition
        confirmation = self.confirmation
        options = confirmation.quote['options']
        payload = {**audition.details, **{key: value for key, value in options.items() if key != 'payment_method'},
                   'customer_id': audition.boss_id, 'service_id': audition.service_id,
                   'escort_mode': 'DOUBLE' if confirmation.candidate.partner_id else 'SINGLE',
                   'providers': [{'provider_id': pk} for pk in confirmation.candidate.provider_ids],
                   'boss_confirmation_method': 'WALLET', 'boss_confirmation': '老板本人站内试音确认',
                   'client_request_id': execution_id}
        return SimpleNamespace(account=staff_request.account, legacy_user=staff_request.legacy_user,
                               path=staff_request.path, data=payload)

    def verify_locked(self, service, profiles, pricing, promotion, coupon, gift, compensation):
        audition = self.audition
        candidate = self.confirmation.candidate
        verify_service(audition, service)
        boss = ClubAccount.objects.filter(pk=audition.boss_id).first()
        if (boss is None or not boss.is_active or not boss.can_login or not boss.license_membership_active
                or boss.business_cycle != audition.boss_cycle):
            raise AuditionConflict('老板的门店身份已变化，付款未执行')
        seats = [(candidate.lead_id, candidate.lead_cycle, candidate.lead_recording)]
        if candidate.partner_id:
            seats.append((candidate.partner_id, candidate.partner_cycle, candidate.partner_recording))
        if len(profiles) != len(seats) or any(profile.account_id != owner_id
                or not recording_is_current(profile.account, cycle, recording, verify_content=True)
                for profile, (owner_id, cycle, recording) in zip(profiles, seats)):
            raise AuditionConflict('报名人选或录音已变化，付款未执行')
        if quote_values(pricing, promotion, coupon, gift, compensation) != self.confirmation.quote['quote']:
            raise AuditionConflict('价格或付款来源已变化，请由老板重新确认')
        now = store_now(audition)
        if now >= audition.expires_at:
            raise AuditionConflict('委托已超时，付款未执行')
        return now

    def audit(self):
        return {'staff_audition_id': self.audition.pk, 'confirmation_id': self.confirmation.pk,
                'confirmed_by_account_id': self.audition.boss_id,
                'confirmed_by_business_cycle': self.audition.boss_cycle,
                'confirmed_at': self.confirmation.confirmed_at.isoformat()}

    def referral_snapshot(self):
        if not getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            return None
        from orders.referral_cycle import capture
        user_id = LegacyAccountMap.objects.filter(account_id=self.audition.boss_id).values_list('legacy_user_id', flat=True).first()
        legacy = get_user_model().objects.filter(pk=user_id).first() if user_id else None
        return capture(self.audition.boss, legacy,
                       self.confirmation.candidate.provider_ids)
