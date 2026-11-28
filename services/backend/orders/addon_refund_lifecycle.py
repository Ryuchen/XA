"""Acquire provider lifecycle locks before add-on refund business locks."""
from functools import wraps

from django.conf import settings
from django.db import DatabaseError
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from stores.db import transaction
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable, WalletBookWritePaused, admit_wallet_write
from wallet.money import COIN_HUNDREDTHS


def current_refund_staff(actor):
    from club_accounts.models import ClubAccount
    from .refunds import authorized_refund

    if actor._state.db != transaction.get_connection().alias:
        raise PermissionDenied('无权操作本店加购退款')
    current = ClubAccount.objects.filter(pk=actor.pk, business_cycle=actor.business_cycle, account_type='STAFF',
        is_active=True, can_login=True, license_membership_active=True).first()
    if not authorized_refund(current):
        raise PermissionDenied('无权操作本店加购退款')
    return current


def _recover_precise_refund(request, order_id, payment_id, proposal_id):
    from wallet.services import resolve_identity
    from .addon_payment import _verify_intent, verify_order_debit_links
    from .addon_refund import _data
    from .addon_refund_execution import verify_precise_execution
    from .models import OrderAddonRefund
    from .points_service_payment import needs_integrated_processing

    try:
        with read_wallet_book():
            refund = OrderAddonRefund.objects.select_related('proposal__case', 'payment__intent__order',
                'payment__buyer_transaction__wallet', 'buyer_transaction__wallet').filter(
                order_id=order_id, payment_id=payment_id, proposal_id=proposal_id).filter(
                Q(payment__intent__confirmation_coin_units_per_coin=COIN_HUNDREDTHS)
                | Q(payment__buyer_transaction__coin_units_per_coin=COIN_HUNDREDTHS)).first()
            if refund is None:
                return None
            order = refund.payment.intent.order
            if needs_integrated_processing(order):
                return None
            if refund.payment.coin_units_per_coin != COIN_HUNDREDTHS or not hasattr(order, 'precise_settlement'):
                raise ValidationError('原加购付款单位或分账凭证待核对')
            current = current_refund_staff(request.account)
            payment = refund.payment
            wallet = payment.buyer_transaction.wallet
            _verify_intent(payment.intent, order)
            if (wallet.account_id, wallet.user_id) != resolve_identity(
                    account_id=order.customer_account_id, user_id=order.customer_id):
                raise ValidationError('原加购退款钱包归属待核对')
            verify_order_debit_links(order, table_exists=True)
            verify_precise_execution(refund)
            data = _data(refund.proposal, account=current, include_execution_receipt=True)
    except (DatabaseError, ValueError) as exc:
        raise WalletBookGateUnavailable() from exc
    current_refund_staff(request.account)
    request._request._business_audit_recorded = True
    return Response({'code': 0, 'data': data})


def protect_addon_refund(fn):
    @wraps(fn)
    def wrapped(view, request, order_id, payment_id, proposal_id):
        if not settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            return protected(view, request, order_id, payment_id, proposal_id)
        from console.permissions import get_account_permissions
        if 'order:refund' not in get_account_permissions(request.account):
            raise PermissionDenied('无权执行退款')
        keys = (order_id, payment_id, proposal_id)
        replay = _recover_precise_refund(request, *keys)
        if replay is not None:
            return replay
        try:
            return protected(view, request, *keys)
        except WalletBookWritePaused:
            replay = _recover_precise_refund(request, *keys)
            if replay is not None:
                return replay
            raise

    def protected(view, request, order_id, payment_id, proposal_id):
        from .models import Order, OrderAddonPayment, OrderAddonRefund
        lifecycle = (getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
            and not OrderAddonRefund.objects.filter(order_id=order_id, payment_id=payment_id, proposal_id=proposal_id).exists())
        if not lifecycle:
            if not settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                return fn(view, request, order_id, payment_id, proposal_id)
            with transaction.atomic():
                admit_wallet_write()
                return fn(view, request, order_id, payment_id, proposal_id)
        from club_accounts.models import ClubAccount
        from club_accounts.provider_lifecycle import ProviderLifecycleError
        from engagement.settlement_lifecycle import capture, lock, verify
        try:
            accounts = capture(order_id)
        except (ProviderLifecycleError, ValueError):
            return Response({'code': 409, 'msg': '加购退款参与陪玩账号待核对'}, status=409)
        with transaction.atomic():
            admit_wallet_write()
            try:
                lock(accounts)
                if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                    from console.payroll_event_barrier import lock_payment_refund_events
                    lock_payment_refund_events()
                Order.objects.select_for_update().get(pk=order_id)
                verify(order_id, accounts)
                cycles = {account.pk: account.business_cycle for account in accounts}
                if any(not ClubAccount.objects.filter(pk=account.pk,
                        account_type=ClubAccount.AccountType.PROVIDER, license_membership_active=True,
                        business_cycle=account.business_cycle).exists() for account in accounts):
                    raise ValueError('加购退款参与陪玩周期已变化')
                payment = OrderAddonPayment.objects.select_related('intent__segment').filter(
                    pk=payment_id, intent__order_id=order_id).first()
                if (not payment or payment.intent.provider_id != payment.intent.segment.provider_account_id
                        or not payment.intent.segment.provider_business_cycle
                        or cycles.get(payment.intent.provider_id) != payment.intent.segment.provider_business_cycle):
                    raise ValueError('加购来源履约段周期待核对')
            except (ProviderLifecycleError, ValueError, Order.DoesNotExist):
                return Response({'code': 409, 'msg': '加购退款来源周期待核对'}, status=409)
            return fn(view, request, order_id, payment_id, proposal_id)
    return wrapped
