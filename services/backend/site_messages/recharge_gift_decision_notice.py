"""Recover recharge gift decisions from their actual approval and ledger."""
from django.conf import settings

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent, record_intent, require_atomic


def enabled():
    return bool(getattr(settings, 'RECHARGE_GIFT_DECISION_NOTICE_RECOVERY_ENABLED', False))


def record(approval):
    require_atomic('充值赠送审批通知须与审批同事务保存')
    from .models import RechargeGiftDecisionNotice
    recharge = approval.recharge
    record_intent(
        RechargeGiftDecisionNotice,
        lookup={'approval': approval},
        defaults={'account_id': recharge.account_id, 'business_cycle': recharge.account_business_cycle,
                  'decision': approval.status, 'decided_at': approval.decided_at,
                  'amount': recharge.gift_amount, 'gift_tx_id': recharge.gift_tx_id},
        mismatch_error='充值赠送通知来源不一致',
        schedule=lambda pk: deliver(pk),
    )


def deliver(notice_id):
    from club_accounts.models import ClubAccount
    from wallet.models import RechargeGiftApproval
    from wallet.recharge_approval import RechargeApprovalError, _verify_original, _verify_completed
    from .models import RechargeGiftDecisionNotice

    def lock_targets(hint):
        account = ClubAccount.objects.select_for_update().filter(pk=hint['account_id']).first()
        notice = RechargeGiftDecisionNotice.objects.select_for_update().filter(
            pk=notice_id, account_id=hint['account_id']).first()
        return notice, account

    def evaluate(notice, account):
        approval = RechargeGiftApproval.objects.select_related(
            'recharge__recharge_tx__wallet', 'recharge__gift_tx').filter(pk=notice.approval_id).first()
        recharge = approval.recharge if approval else None
        wallet = recharge.recharge_tx.wallet if recharge and recharge.recharge_tx_id else None
        cycle = notice.business_cycle
        valid = bool(
            type(cycle) is int and cycle > 0 and recharge and recharge.account_id == notice.account_id
            and recharge.account_business_cycle == cycle and approval.status == notice.decision
            and notice.decision in ('APPROVED', 'REJECTED') and approval.decided_at == notice.decided_at
            and approval.decided_by_id and recharge.gift_amount == notice.amount and recharge.gift_tx_id == notice.gift_tx_id
        )
        if valid:
            try:
                _verify_original(recharge, approval, wallet)
                _verify_completed(recharge, approval, wallet)
            except RechargeApprovalError:
                valid = False
        if not valid:
            return DeliveryDecision.review('充值赠送审批、流水或原周期待核对')
        if not account_matches_cycle(account, cycle, account_type='BOSS'):
            return DeliveryDecision.skip('原账号业务周期已变化')
        from stores.context import current_currency_name
        amount = notice.amount // recharge.coin_units_per_coin
        preview = (f'赠送 {amount} {current_currency_name()}已按审批结果到账' if notice.amount
                   else '审批结果已生效，本次无赠送金额')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='SYSTEM',
            title='充值赠送审批完成',
            preview=preview,
        )

    deliver_intent(
        notice_id,
        model=RechargeGiftDecisionNotice,
        initial_fields=('account_id',),
        lock_targets=lock_targets,
        evaluate=evaluate,
        status_tracked=True,
    )
