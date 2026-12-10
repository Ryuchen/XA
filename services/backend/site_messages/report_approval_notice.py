"""Persist and retry the actual provider report approval notification."""
from django.conf import settings
from stores.db import transaction

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent, require_atomic


def enabled():
    return (getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
            and getattr(settings, 'REPORT_APPROVAL_NOTICE_RECOVERY_ENABLED', False))


def record(report, order, cycle, preview, *, kind='APPROVED', detail=''):
    from .models import ReportApprovalNotice
    require_atomic('报单通知须与审核同事务保存')
    if kind not in ('APPROVED', 'REJECTED') or report.status != kind:
        raise ValueError('报单审核通知来源状态无效')
    intent = ReportApprovalNotice.objects.create(report=report, account_id=report.provider_account_id,
        business_cycle=cycle, audited_at=report.audited_at, kind=kind, preview=preview, detail=detail)
    transaction.on_commit(lambda: deliver(intent.pk), robust=True)


def deliver(pk):
    from club_accounts.models import ClubAccount
    from wallet.models import ProviderReport
    from .models import ReportApprovalNotice
    from .order_cycle import recipient_cycle

    def lock_targets(info):
        account = ClubAccount.objects.select_for_update().filter(pk=info['account_id']).first()
        report = ProviderReport.objects.select_for_update().filter(pk=info['report_id']).first()
        intent = ReportApprovalNotice.objects.select_for_update().filter(pk=pk).first()
        return intent, (account, report)

    def evaluate(intent, ctx):
        account, report = ctx
        if not report or report.provider_account_id != intent.account_id:
            return DeliveryDecision.review('报单来源待核对')
        if (report.status != intent.kind or report.audited_at != intent.audited_at
                or (intent.kind == 'REJECTED' and intent.detail != f'驳回原因：{report.audit_remark}')):
            return DeliveryDecision.skip('原审核状态已变化')
        if not intent.business_cycle or (report.order_id and recipient_cycle(report.order, intent.account_id) != intent.business_cycle):
            return DeliveryDecision.review('报单原业务周期待核对')
        if not account_matches_cycle(account, intent.business_cycle):
            return DeliveryDecision.skip('接收人已退出原业务周期')
        from wallet.settlement_display import manual_report_credit
        if not report.order_id and (intent.kind != 'APPROVED' or not manual_report_credit(report, require_audit=True)):
            return DeliveryDecision.review('独立报单原入账待核对')
        return DeliveryDecision.send(
            account=account,
            business_cycle=intent.business_cycle,
            msg_type='ORDER' if report.order_id else 'SYSTEM',
            recipient_id=report.provider_id,
            title='报单审核通过' if intent.kind == 'APPROVED' else '报单审核未通过',
            preview=intent.preview,
            detail=intent.detail,
            related_order_id=report.order_id,
            action_url='/pages/report/index',
        )

    deliver_intent(
        pk,
        model=ReportApprovalNotice,
        initial_fields=('account_id', 'report_id'),
        lock_targets=lock_targets,
        evaluate=evaluate,
        status_tracked=True,
    )
