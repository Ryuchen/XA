"""Read an owner's existing card records in the authenticated store context."""

from django.core.exceptions import PermissionDenied
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from club_accounts.tokens import account_for_claims
from wallet.models import BossCard
from wallet.money import COIN_HUNDREDTHS


def _owned_cards(token):
    # The caller supplies request.auth from ClubAccountAuthentication. Resolve
    # it again against the current store and account before reading history.
    if not isinstance(token, AccessToken):
        raise PermissionDenied('请使用本店老板身份登录')
    try:
        owner = account_for_claims(token)
    except TokenError as exc:
        raise PermissionDenied(str(exc)) from exc
    if owner.account_type != ClubAccount.AccountType.BOSS:
        raise PermissionDenied('请使用本店老板身份登录')
    return BossCard.objects.filter(boss_id=owner.pk)


def _card_snapshot(card):
    terms = card.opening_terms()
    return {
        'card_id': card.pk,
        'store_slug': terms.store_slug,
        'status': card.status,
        'principal_hundredths': card.principal_hundredths,
        'principal_coins': card.principal_hundredths // COIN_HUNDREDTHS,
        'opening_terms': {
            'tier_id': terms.tier_id,
            'tier_version': terms.tier_version,
            'price_rate': terms.price_rate,
            'eligible_service_ids': sorted(terms.eligible_service_ids),
        },
        'consumed_hundredths': None,
        'refunded_hundredths': None,
    }


def list_owned_store_cards(token):
    """List recorded cards regardless of current eligibility for new purchases."""
    return [_card_snapshot(card) for card in _owned_cards(token).order_by('pk')]


def read_owned_store_card(token, card_id):
    """Read one card and its recorded receipts, or raise BossCard.DoesNotExist."""
    cards = _owned_cards(token)
    if type(card_id) is not int or card_id <= 0:
        raise BossCard.DoesNotExist('店存卡不存在')
    card = cards.get(pk=card_id)
    result = _card_snapshot(card)
    result['receipts'] = [
        {
            'receipt_id': receipt.pk,
            'kind': receipt.kind,
            'trade_no': receipt.trade_no,
            'recorded_paid_fen': receipt.paid_fen,
            # The retained record does not attest to channel settlement.
            'received_fen': None,
            'recorded_at': receipt.recorded_at,
        }
        for receipt in card.receipts.order_by('recorded_at', 'pk')
    ]
    return result
