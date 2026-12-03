"""Read evidence of original principal credits in the current store."""

from django.db.models import Exists, OuterRef

from stores.context import current_store
from wallet.closure_card_readiness import _matches_posted_receipt
from wallet.store_card_models import BossCard, StoreCardReceipt, StoreReceiptClaim


def checked_store_card_receipts(card):
    """Yield each receipt, its linked credit, and whether the original posting is proven."""
    store = current_store()
    if store is None or card._state.db != store.database_alias:
        raise BossCard.DoesNotExist
    claim = StoreReceiptClaim.objects.filter(receipt_key=OuterRef('receipt_key'), purpose=StoreReceiptClaim.Purpose.CARD)
    receipts = card.receipts.select_related(
        'credit__cash_proof__bank_entry', 'credit__cash_proof__purchase_order',
    ).annotate(has_card_claim=Exists(claim)).order_by('recorded_at', 'pk')
    entries = [(receipt, getattr(receipt, 'credit', None)) for receipt in receipts]
    openings = [
        credit for receipt, credit in entries
        if receipt.kind == StoreCardReceipt.Kind.OPENING and credit is not None
        and _matches_posted_receipt(card, receipt, credit, store.slug)
    ]
    opening = openings[0] if len(openings) == 1 else None
    for receipt, credit in entries:
        verified = (
            opening is not None and credit is not None
            and credit.cash_proof.boss_cycle == opening.cash_proof.boss_cycle
            and (credit is opening or _matches_posted_receipt(card, receipt, credit, store.slug))
        )
        yield receipt, credit, verified


def read_store_card_history(card_id):
    if current_store() is None:
        raise BossCard.DoesNotExist
    card = BossCard.objects.get(pk=card_id)
    return [
        {
            'credit_id': credit.pk if credit is not None else None,
            'kind': receipt.kind,
            'recorded_at': receipt.recorded_at,
            'status': 'VERIFIED' if verified else 'REVIEW_REQUIRED',
            'credited_hundredths': credit.credited_hundredths if verified else None,
        }
        for receipt, credit, verified in checked_store_card_receipts(card)
    ]
