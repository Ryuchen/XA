"""Admit a platform review or recover its posted result during wallet cutover."""
from rest_framework.exceptions import ValidationError
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write


def resolve_with_wallet_gate(resolver, source_id, reviews, verify_receipt, *, request_id, actor_id, **terms):
    try:
        admit_wallet_write()
    except WalletBookWritePaused:
        review = reviews.first()
        if review is None:
            if reviews.model.objects.filter(request_id=request_id).exists():
                raise ValidationError('请求编号已用于其他核对')
            raise
        if review.request_id != request_id or any(getattr(review, key) != value for key, value in terms.items()):
            raise ValidationError('该记录已核对，请查看原处理结果')
        return verify_receipt(review)
    return resolver(source_id, request_id=request_id, actor_id=actor_id, **terms)


def verify_vip_review_scope(review):
    decision = review.decision
    order = decision.order
    if (decision.account_id != order.customer_account_id or decision.business_cycle != order.business_cycle
            or not decision.paid_units or review.outcome not in ('ALLOW', 'DENY')
            or (review.vip_applied and review.outcome != 'ALLOW')
            or (review.vip_recalculation_pending and not review.vip_applied)):
        raise ValidationError('原会员成长核对记录待核对')
    return decision
