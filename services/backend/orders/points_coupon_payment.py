"""Keep the redeemed voucher tied to the original precise points payment."""
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from coupons.models import UserCoupon


MARKER = 'points_wallet_coupon_v1'


def capture(order, coupon):
    if not coupon:
        if order.coupon_discount:
            raise ValidationError('优惠券抵扣缺少原核销凭证')
        return None
    if ((coupon.order_id, coupon.account_id, coupon.business_cycle)
            != (order.pk, order.customer_account_id, order.business_cycle)
            or coupon.status != UserCoupon.Status.USED or not coupon.used_at):
        raise ValidationError('原优惠券核销待核对')
    return {'user_coupon_id': coupon.pk, 'coupon_id': coupon.coupon_id, 'order_id': order.pk,
            'account_id': coupon.account_id, 'cycle': coupon.business_cycle, 'name': coupon.coupon.name,
            'used_at': coupon.used_at.isoformat(), 'restore_on_refund': coupon.restore_on_refund,
            'discount_units': order.coupon_discount}


def verify(order, *, refund=None, lock=False):
    return verify_facts(order, order.funding_terms.get(MARKER), refund=refund, lock=lock,
                        required=MARKER in order.funding_terms)


def verify_facts(order, facts, *, refund=None, lock=False, required=False):
    if refund is not None and not isinstance(refund.benefit_effects, dict):
        raise ValidationError('原优惠券退款凭证待核对')
    if facts is None:
        if (order.coupon_discount or required
                or (refund is None and order.used_coupons.exists())
                or (refund is not None and refund.benefit_effects.get('order_coupon_results') != [])):
            raise ValidationError('原优惠券核销凭证缺失')
        return None
    if (not isinstance(facts, dict) or type(facts.get('user_coupon_id')) is not int
            or type(facts.get('restore_on_refund')) is not bool or not isinstance(facts.get('name'), str)
            or (facts.get('order_id'), facts.get('account_id'), facts.get('cycle'), facts.get('discount_units'))
                != (order.pk, order.customer_account_id, order.business_cycle, order.coupon_discount)):
        raise ValidationError('原优惠券核销凭证待核对')
    coupons = UserCoupon.objects.filter(pk=facts['user_coupon_id'], coupon_id=facts.get('coupon_id'),
                                        account_id=order.customer_account_id, business_cycle=order.business_cycle)
    row = (coupons.select_for_update() if lock else coupons).first()
    if not row:
        raise ValidationError('原优惠券归属待核对')
    if refund is not None:
        stamp = facts.get('used_at')
        try:
            used_at = parse_datetime(stamp) if isinstance(stamp, str) else None
        except ValueError:
            used_at = None
        if (not used_at or not used_at.tzinfo or used_at > refund.created_at
                or refund.benefit_effects.get('order_coupon_results') != refund_effects(facts)):
            raise ValidationError('原优惠券退款凭证待核对')
        if facts['restore_on_refund']:
            if (row.order_id == order.pk or (row.status == UserCoupon.Status.USED and (
                    not row.used_at or row.used_at < refund.created_at or not coupons.filter(
                        order_id=row.order_id, order__customer_account_id=order.customer_account_id,
                        order__business_cycle=order.business_cycle).exists()))
                    or (row.status != UserCoupon.Status.USED and (row.order_id or row.used_at))):
                raise ValidationError('原优惠券仍占用或复用归属待核对')
        elif row.order_id != order.pk or row.status != UserCoupon.Status.USED or row.used_at != used_at:
            raise ValidationError('原优惠券保留状态待核对')
    elif (row.order_id != order.pk or row.status != UserCoupon.Status.USED or not row.used_at
            or row.used_at.isoformat() != facts.get('used_at') or row.restore_on_refund != facts['restore_on_refund']
            or order.used_coupons.exclude(pk=row.pk).exists()):
        raise ValidationError('原优惠券核销待核对')
    return facts


def refund_effects(facts):
    if facts is None:
        return []
    return [{'user_coupon_id': facts['user_coupon_id'], 'name': facts['name'],
             'outcome': 'RETURNED' if facts['restore_on_refund'] else 'NOT_RETURNED'}]


def restore_locked(order):
    from coupons.benefits import restore_order_coupons

    facts = verify(order, lock=True)
    if facts and facts['restore_on_refund']:
        if restore_order_coupons(order, user_coupon_id=facts['user_coupon_id']) != 1:
            raise ValidationError('原优惠券未能按核销凭证返还')
    return refund_effects(facts)
