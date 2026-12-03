"""Read the current store member's pass purchases and original fund receipts."""

from contextlib import contextmanager

from django.conf import settings
from django.core.exceptions import ValidationError as LedgerValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.models import ClubAccount, LegacyAccountMap
from club_accounts.permissions import IsClubAccountAuthenticated
from wallet.models import IdempotencyKey, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.receipts import fingerprint_for
from wallet.services import DERIVED_KEY_PREFIX, normalize_request_id

from .models import EscortProfile, ProviderPassPurchase
from .pass_repayment import verify_refund_funding
from .pass_rules import has_pass_refund_source_reversal


PAGE_SIZE = 20
HISTORY_LINKS = (
    'transaction__wallet', 'point_redemption__ledger', 'refund__points_return_ledger',
    'refund__provider_transaction__wallet', 'refund__shop_transaction__wallet__user',
    'refund__shop_transaction__reversal_of',
)


def owned_pass_purchases(account, provider_id, legacy_user_id):
    owner = Q(account=account)
    if legacy_user_id == provider_id:
        owner |= Q(account__isnull=True)
    return ProviderPassPurchase.objects.filter(
        owner, provider_id=provider_id, business_cycle=account.business_cycle,
    )


def _is_pass_entry(tx, kind):
    return tx.tx_type == kind and tx.status == Transaction.Status.SUCCESS and tx.order_id is None


def _is_posted(tx, kind):
    return _is_pass_entry(tx, kind) and tx.balance_after == tx.balance_before + tx.amount


def _original_payment_matches(purchase, account_id):
    payment = purchase.transaction
    return (
        _is_posted(payment, Transaction.TxType.PASS_PURCHASE)
        and payment.reversal_of_id is None and purchase.paid_amount > 0
        and payment.amount == -convert_coin_units(purchase.paid_amount, LEGACY_COIN_UNITS, payment.coin_units_per_coin)
        and payment.wallet.user_id == purchase.provider_id
        and payment.wallet.account_id in (None, account_id)
        and purchase.account_id in (None, account_id)
        and (purchase.account_id is not None or payment.wallet.account_id is not None
             or LegacyAccountMap.objects.filter(account_id=account_id, legacy_user_id=purchase.provider_id).exists())
    )


def _original_points_match(purchase, account_id):
    redemption = getattr(purchase, 'point_redemption', None)
    if redemption is None:
        return purchase.point_discount_amount == 0
    ledger = redemption.ledger
    return (redemption.discount_units == purchase.point_discount_amount and ledger.account_id == account_id
            and ledger.kind == 'PASS_POINTS' and ledger.event_key == f'pass:{purchase.pk}:points'
            and ledger.amount == -redemption.points_hundredths)


def _refund_credit_matches(purchase, refund, account_id):
    payment, credit = purchase.transaction, refund.provider_transaction
    return (refund.account_id == account_id and refund.amount == purchase.paid_amount and credit.reversal_of_id == payment.pk
            and credit.wallet_id == payment.wallet_id and credit.created_at >= payment.created_at
            and _is_pass_entry(credit, Transaction.TxType.PASS_PURCHASE))


def _refund_cash_verified(purchase, refund, account_id):
    credit = refund.provider_transaction
    if not _refund_credit_matches(purchase, refund, account_id) or credit.balance_after != credit.balance_before + credit.amount:
        return False
    try:
        verify_refund_funding(refund)
    except (LedgerValidationError, ValueError):
        return False
    debit = refund.shop_transaction
    return debit is None or (
        _is_posted(debit, Transaction.TxType.PASS_INCOME)
        and debit.external_tx_id == credit.tx_no and debit.created_at >= credit.created_at
        and debit.wallet.account_id is None and debit.wallet.user_id is not None
        and debit.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME
    )


def _refund_verified(purchase, refund, account_id):
    if not _refund_cash_verified(purchase, refund, account_id):
        return False
    redemption = getattr(purchase, 'point_redemption', None)
    returned = refund.points_return_ledger
    if redemption is None:
        return refund.points_returned == 0 and returned is None
    return (returned is not None and returned.account_id == refund.account_id
            and returned.kind == 'PASS_POINTS_RETURN' and returned.event_key == f'pass:{purchase.pk}:points-refund'
            and returned.amount == refund.points_returned == redemption.points_hundredths)


def _original_shop_income_rows(payment):
    return Transaction.objects.filter(
        external_tx_id=payment.tx_no, tx_type=Transaction.TxType.PASS_INCOME,
    ).order_by('pk')


def _unique_shop_refund_debit(credit, debit):
    if debit is not None and debit.external_tx_id != credit.tx_no:
        return False
    debit_ids = Transaction.objects.filter(external_tx_id=credit.tx_no, tx_type=Transaction.TxType.PASS_INCOME,
        amount__lt=0, status=Transaction.Status.SUCCESS).values_list('pk', flat=True)[:2]
    return list(debit_ids) == ([debit.pk] if debit else [])


def _known_shop_reversal(purchase, refund, account_id, income):
    credit, debit = refund.provider_transaction, refund.shop_transaction
    funded = refund.funded_coin_hundredths
    if (not _refund_credit_matches(purchase, refund, account_id)
            or purchase.account_id != account_id or credit.wallet.account_id != account_id
            or credit.coin_units_per_coin != COIN_HUNDREDTHS or credit.amount <= 0
            or not funded or debit.coin_units_per_coin != COIN_HUNDREDTHS or debit.amount != -funded
            or debit.wallet_id != income.wallet_id
            or debit.created_at < max(income.created_at, credit.created_at)
            or not _is_posted(debit, Transaction.TxType.PASS_INCOME)):
        return False
    return _unique_shop_refund_debit(credit, debit)


def _shop_income_verified(purchase, refund, account_id, *, required, allow_unverified_credit=False):
    payment = purchase.transaction
    debit = refund.shop_transaction if refund is not None else None
    linked_income_required = _requires_original_income(purchase, refund)
    debit_needs_source = debit is not None and (debit.reversal_of_id is not None or linked_income_required)
    if (refund is not None and not linked_income_required and not debit_needs_source
            and not _unique_shop_refund_debit(refund.provider_transaction, debit)):
        return False
    income_rows = _original_shop_income_rows(payment)
    receipts = list(income_rows.filter(status=Transaction.Status.SUCCESS).select_related('wallet__user')[:2])
    if not receipts:
        # A legacy receipt can lack an income row, but a failed posting is evidence to review.
        return not required and not debit_needs_source and not income_rows.exists()
    if len(receipts) != 1:
        return False
    income = receipts[0]
    if not (_is_posted(income, Transaction.TxType.PASS_INCOME) and income.reversal_of_id is None
            and income.external_tx_id == payment.tx_no
            and income.wallet.account_id is None and income.wallet.user_id is not None
            and income.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME
            and income.created_at >= payment.created_at and income.coin_units_per_coin == payment.coin_units_per_coin
            and income.amount == -payment.amount):
        return False
    reversals = income.reversals.filter(status=Transaction.Status.SUCCESS)
    if debit_needs_source:
        if debit.reversal_of_id != income.pk:
            return False
        if not (
            _refund_cash_verified(purchase, refund, account_id)
            or (allow_unverified_credit and _known_shop_reversal(purchase, refund, account_id, income))
        ):
            return False
        reversals = reversals.exclude(pk=debit.pk)
    return not reversals.exists()


def _purchase_cash_verified(purchase, account_id, refund, *, require_income=True, allow_unverified_credit=False):
    try:
        if not _original_payment_matches(purchase, account_id):
            return False
    except ValueError:
        return False
    payment = purchase.transaction
    if ProviderPassPurchase.objects.filter(transaction_id=payment.pk).exclude(pk=purchase.pk).exists():
        return False
    reversals = payment.reversals.filter(status=Transaction.Status.SUCCESS, amount__gt=0)
    if refund is not None:
        reversals = reversals.exclude(pk=refund.provider_transaction_id)
    return not reversals.exists() and _shop_income_verified(
        purchase, refund, account_id, required=require_income, allow_unverified_credit=allow_unverified_credit,
    )


def _requires_original_income(purchase, refund):
    # Older refunds did not bind their funding debit to a source income.
    # A hundredths refund must prove the original income even with zero funding.
    return (
        refund is None or purchase.transaction.coin_units_per_coin != LEGACY_COIN_UNITS
        or refund.provider_transaction.coin_units_per_coin != LEGACY_COIN_UNITS
    )


def _refund_sources_clear(payment):
    if payment.wallet.coin_units_per_coin == LEGACY_COIN_UNITS:
        return True
    receipts = list(_original_shop_income_rows(payment).filter(status=Transaction.Status.SUCCESS)[:2])
    return (len(receipts) == 1 and not has_pass_refund_source_reversal(receipts[0])
            and not has_pass_refund_source_reversal(payment))


def pass_purchase_data(purchase, *, now, units, account_id):
    redemption = getattr(purchase, 'point_redemption', None)
    refund = getattr(purchase, 'refund', None)
    points_verified = _original_points_match(purchase, account_id)
    paid = points_verified and _purchase_cash_verified(
        purchase, account_id, refund, require_income=_requires_original_income(purchase, refund),
        allow_unverified_credit=True,
    )
    refunded = paid and refund is not None and _refund_verified(purchase, refund, account_id)
    pending = paid and refund is None and purchase.starts_at > now
    refundable = pending and _refund_sources_clear(purchase.transaction)
    status = 'REVIEW'
    if refunded:
        status = 'REFUNDED'
    elif paid and refund is None:
        status = 'PENDING' if pending else 'ACTIVE' if purchase.expires_at > now else 'EXPIRED'
    points_used = redemption.points_hundredths if redemption else 0
    return {
        'id': purchase.pk,
        'tier': purchase.tier,
        'tier_display': purchase.get_tier_display(),
        'days': purchase.days,
        'paid_amount': convert_coin_units(purchase.paid_amount, LEGACY_COIN_UNITS, units) if paid else None,
        'starts_at': purchase.starts_at,
        'point_discount_amount': (convert_coin_units(purchase.point_discount_amount, LEGACY_COIN_UNITS, units)
                                  if points_verified else None),
        'points_hundredths': points_used if points_verified else None,
        'points_returned': refund.points_returned if refunded else 0 if refund is None else None,
        'refunded_amount': convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units) if refunded else None,
        'expires_at': purchase.expires_at,
        'created_at': purchase.created_at,
        'refunded': refunded,
        'refundable': refundable,
        'status': status,
    }


def _purchase_page(purchases, before_id):
    if before_id is not None:
        if (len(before_id) > 19 or not before_id.isascii() or not before_id.isdigit()
                or not 1 <= int(before_id) < 2**63):
            raise ValidationError({'before_id': '分页编号无效'})
        cursor_id = int(before_id)
        cursor = purchases.filter(pk=cursor_id).values_list('created_at', flat=True).first()
        if cursor is None:
            raise ValidationError({'before_id': '分页编号无效'})
        purchases = purchases.filter(Q(created_at__lt=cursor) | Q(created_at=cursor, pk__lt=cursor_id))
    rows = list(purchases.order_by('-created_at', '-pk')[:PAGE_SIZE + 1])
    next_before_id = rows[PAGE_SIZE - 1].pk if len(rows) > PAGE_SIZE else None
    return rows[:PAGE_SIZE], next_before_id


@method_decorator(never_cache, name='dispatch')
class ProviderPassReadView(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]

    @contextmanager
    def owner_purchases(self, request):
        if not isinstance(request.auth, AccessToken):
            raise NotAuthenticated('请使用本店陪玩身份登录')
        account = request.account
        if account.account_type != ClubAccount.AccountType.PROVIDER:
            raise PermissionDenied('仅陪玩本人可查看通行证购买记录')

        profiles = EscortProfile.objects.filter(account=account)
        profile = profiles.only('user').first()
        if profile is None:
            raise PermissionDenied('陪玩资料不完整，请联系客服核对')

        legacy_user_id = getattr(request.legacy_user, 'pk', None)
        yield owned_pass_purchases(account, profile.user_id, legacy_user_id)

        # Recheck the original login and profile after materializing the result.
        if (not profiles.filter(pk=profile.pk, user_id=profile.user_id).exists()
                or ClubAccountAuthentication().authenticate(request) is None
                or request.account.pk != account.pk or request.account.business_cycle != account.business_cycle
                or getattr(request.legacy_user, 'pk', None) != legacy_user_id):
            raise AuthenticationFailed('陪玩账号已变化，请重新登录')


class ProviderPassHistoryView(ProviderPassReadView):
    def get(self, request):
        with self.owner_purchases(request) as purchases:
            rows, next_before_id = _purchase_page(
                purchases.select_related(*HISTORY_LINKS), request.query_params.get('before_id'),
            )
            now = timezone.now()
            items = []
            for row in rows:
                units = row.transaction.coin_units_per_coin
                items.append({
                    **pass_purchase_data(row, now=now, units=units, account_id=request.account.pk),
                    'coin_units_per_coin': units,
                })
        return Response({'code': 0, 'data': {'items': items, 'next_before_id': next_before_id}})


def _recorded_amounts_match(record, expected):
    # Older stored receipts may omit fields that were added later.
    return all(key not in record or (type(record[key]) is int and record[key] == value)
               for key, value in expected.items())


def _receipt_purchase(receipt, purchases, purchase_id, payload, account):
    body = receipt.response
    if not isinstance(body, dict) or type(body.get('code')) is not int or body['code'] != 0:
        return None
    data = body.get('data')
    if not isinstance(data, dict):
        return None
    if purchase_id is not None:
        refund_id = data.get('refund_id')
        if type(data.get('purchase_id')) is not int or data['purchase_id'] != purchase_id or type(refund_id) is not int:
            return None
        purchase = (purchases.filter(pk=purchase_id, refund__pk=refund_id, refund__account=account)
                    .select_related(*HISTORY_LINKS).first())
        if purchase is None:
            return None
        refund = purchase.refund
        if not (_purchase_cash_verified(purchase, account.pk, refund,
                                        require_income=_requires_original_income(purchase, refund))
                and _original_points_match(purchase, account.pk) and _refund_verified(purchase, refund, account.pk)):
            return None
        expected = {
            'refunded_amount': refund.provider_transaction.amount,
            'coin_units_per_coin': refund.provider_transaction.coin_units_per_coin,
            'points_returned': refund.points_returned,
        }
        return purchase.pk if _recorded_amounts_match(data, expected) else None

    # The original purchase receipt holds the then-active pass in its history.
    # Use its recorded purchase ID; never return that historical wallet or history as current.
    history = data.get('history')
    tier = data.get('active_tier')
    if (not isinstance(history, list) or not data.get('expires_at')
            or not isinstance(tier, str) or tier != str(payload.get('tier', '')).upper()):
        return None
    rows = [row for row in history if isinstance(row, dict) and type(row.get('id')) is int
            and row.get('tier') == tier and row.get('expires_at') == data['expires_at']
            and row.get('refunded', False) is False]  # Older purchase snapshots predate the refund field.
    if len(rows) != 1:
        return None
    row = rows[0]
    purchase = purchases.filter(pk=row['id'], tier=tier).select_related(*HISTORY_LINKS).first()
    if not (purchase is not None and _original_points_match(purchase, account.pk)
            and _purchase_cash_verified(purchase, account.pk, getattr(purchase, 'refund', None))):
        return None
    payment = purchase.transaction
    redemption = getattr(purchase, 'point_redemption', None)
    expected = {
        'paid_amount': -payment.amount,
        'point_discount_amount': convert_coin_units(purchase.point_discount_amount, LEGACY_COIN_UNITS, payment.coin_units_per_coin),
        'points_hundredths': redemption.points_hundredths if redemption else 0,
    }
    if not (_recorded_amounts_match(data, {'coin_units_per_coin': payment.coin_units_per_coin})
            and _recorded_amounts_match(row, expected)):
        return None
    return purchase.pk


class ProviderPassReceiptView(ProviderPassReadView):
    def post(self, request):
        with self.owner_purchases(request) as purchases:
            original = request.data
            if not isinstance(original, dict):
                raise ValidationError('请提供原通行证请求')
            request_id = original.get('client_request_id')
            payload = original.get('payload')
            operation = original.get('operation')
            purchase_id = original.get('purchase_id')
            if (not isinstance(request_id, str) or not request_id or normalize_request_id(request_id) != request_id
                    or request_id.startswith(DERIVED_KEY_PREFIX) or not isinstance(payload, dict)
                    or payload.get('client_request_id') != request_id):
                raise ValidationError('请提供有效原请求号及完整原内容')
            path = request.path.removesuffix('resolve/')
            if operation == 'purchase' and 'purchase_id' not in original:
                scope = 'provider.pass'
            elif operation == 'refund' and type(purchase_id) is int and 0 < purchase_id < 2**63:
                scope = 'provider.pass.refund'
                path += f'{purchase_id}/refund/'
            else:
                raise ValidationError('请提供原操作及对应的通行证购买编号')

            receipt = IdempotencyKey.objects.filter(account=request.account, request_id=request_id).first()
            result = {'status': 'UNKNOWN', 'operation': operation, 'client_request_id': request_id}
            # A store database collation can match a differently cased request number.
            if receipt is not None and receipt.request_id == request_id:
                if ((receipt.scope and receipt.scope != scope) or
                        (receipt.request_fingerprint and receipt.request_fingerprint != fingerprint_for(path, payload))):
                    return Response({'code': 409, 'errorCode': 'REQUEST_ID_CONFLICT',
                                     'msg': '请求号与原操作或原内容不符，请核对原记录'}, status=409)
                if receipt.scope == scope and receipt.request_fingerprint:
                    owned_id = _receipt_purchase(receipt, purchases, purchase_id, payload, request.account)
                    if owned_id is not None:
                        result.update(status='COMMITTED', purchase_id=owned_id)
        return Response({'code': 0, 'data': result})
