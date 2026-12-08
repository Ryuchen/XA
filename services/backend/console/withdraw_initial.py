"""Store review must not mark a withdrawal as paid."""
from django.utils import timezone
from django.conf import settings
from rest_framework.response import Response
from stores.db import transaction
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.models import WithdrawalRelease, WithdrawRequest
from common.api_envelope import error_response


def _same_review(row, request):
    from .views_wallet import _withdraw_claim_is_current
    return (row is not None and row.workflow_version == 2 and row.audited_at is not None
            and row.auditor_account_id == request.account.pk and row.claimed_by_account_id == request.account.pk
            and _withdraw_claim_is_current(row, request.data.get('expected_claimed_at')))


def _approval_replay(view, request, row):
    if not (_same_review(row, request) and row.status == WithdrawRequest.Status.STORE_APPROVED):
        return None
    from wallet.withdraw_notifications import _verify_message_fact
    try:
        verified = _verify_message_fact(row, 'store_approved')
    except ValueError:
        verified = False
    if not verified:
        return Response({'code': 409, 'msg': '原门店初审及冻结凭证待核对'}, status=409)
    return Response({'code': 0, 'data': view.get_serializer(row).data, 'msg': '门店初审已通过'})


def rejection_replay(view, request, row, reason):
    if not (_same_review(row, request) and row.status == WithdrawRequest.Status.REJECTED and row.audit_remark == reason):
        return None
    from wallet.withdraw_notifications import _verify_message_fact
    try:
        verified = (WithdrawalRelease.objects.filter(withdrawal=row, reason=reason).exists()
                    and _verify_message_fact(row, 'store_rejected'))
    except ValueError:
        verified = False
    if not verified:
        return Response({'code': 409, 'msg': '原门店驳回及解冻凭证待核对'}, status=409)
    return Response({'code': 0, 'data': view.get_serializer(row).data, 'msg': '提现已驳回'})


def store_approve(view, request, pk):
    if request.data.get('payout_reference'):
        return Response({'code': 400, 'msg': '门店仅能初审，请勿登记打款；请刷新页面'})
    provider = None
    if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
        from club_accounts.models import ClubAccount
        from club_accounts.provider_lifecycle import ensure_provider_lifecycle, ProviderLifecycleError
        provider_id = WithdrawRequest.objects.filter(pk=pk).values_list('account_id', flat=True).first()
        provider = ClubAccount.objects.filter(pk=provider_id, account_type='PROVIDER').first()
        if provider is None:
            return Response({'code': 409, 'msg': '提现所属陪玩待核对'}, status=409)
        try:
            ensure_provider_lifecycle(provider)
        except ProviderLifecycleError:
            return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验'}, status=503)
    with transaction.atomic():
        try:
            admit_wallet_write()
        except WalletBookWritePaused:
            replay = _approval_replay(view, request, WithdrawRequest.objects.filter(pk=pk).first())
            if replay is not None:
                return replay
            raise
        if provider is not None:
            from club_accounts.provider_lifecycle import lock_provider_operation
            try:
                lock_provider_operation(provider)
            except ProviderLifecycleError:
                return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验'}, status=503)
        row = WithdrawRequest.objects.select_for_update().filter(pk=pk).first()
        if row is None:
            return Response({'code': 404, 'msg': '提现申请不存在'}, status=404)
        if row.workflow_version != 2:
            return Response({'code': 409, 'msg': '历史提现须先人工核实付款状态，不能直接审核'}, status=409)
        from .views_wallet import _withdraw_claim_is_current
        replay = _approval_replay(view, request, row)
        if replay is not None:
            return replay
        if row.status != WithdrawRequest.Status.PENDING:
            return Response({'code': 409, 'msg': '提现状态已变化，请刷新'}, status=409)
        from wallet.withdraw_lifecycle import matches_cycle
        if ((provider is not None and (row.account_id != provider.pk
                or row.account_business_cycle != provider.business_cycle)) or not matches_cycle(row)):
            return Response({'code': 409, 'msg': '提现申请账号周期待核对'}, status=409)
        if row.claimed_by_account_id != request.account.pk or not _withdraw_claim_is_current(row, request.data.get('expected_claimed_at')):
            return Response({'code': 409, 'msg': '领取状态已变化，请刷新后重新核对'}, status=409)
        # Freeze is shared by other pending withdrawals and income holds, so
        # verify this application's own pending debit while accepting a larger
        # aggregate frozen balance. Initial review never moves wallet funds.
        from wallet.models import Wallet, compute_withdraw_tax
        from wallet.withdraw_release import frozen_withdrawal_locked
        wallet = Wallet.objects.select_for_update().filter(account_id=row.account_id).first()
        from orders.aftersale_withdrawal_hold import ERROR_CODE, MESSAGE, withdrawal_held
        if withdrawal_held(row.account_id, row.account_business_cycle):
            return error_response(409, ERROR_CODE, MESSAGE)
        try:
            frozen_withdrawal_locked(row, wallet)
        except ValueError:
            return Response({'code': 409, 'msg': '提现冻结或申请流水待核对，暂不能初审'}, status=409)
        if (not 0 <= row.tax_rate <= 100 or row.tax_amount != compute_withdraw_tax(row.amount, row.tax_rate)
                or row.actual_amount != row.amount - row.tax_amount or row.payout_fen <= 0):
            return Response({'code': 409, 'msg': '提现冻结或申请流水待核对，暂不能初审'}, status=409)
        row.status = WithdrawRequest.Status.STORE_APPROVED
        row.auditor, row.auditor_account, row.audited_at = request.legacy_user, request.account, timezone.now()
        row.save(update_fields=['status', 'auditor', 'auditor_account', 'audited_at', 'updated_at'])
        from wallet.withdraw_notifications import withdrawal_message
        withdrawal_message(row, 'store_approved')
        from wallet.notifier import notify_withdraw_update
        transaction.on_commit(lambda: notify_withdraw_update(row))
    return Response({'code': 0, 'data': view.get_serializer(row).data, 'msg': '门店初审通过，等待平台财务审核'})
