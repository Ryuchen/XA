from django.db.models import F

from orders.models import OrderAddonPayment, OrderAddonSettlement, OrderSegmentAddonSettlement
from wallet.addon_transactions import addon_links
from wallet.models import Transaction


def addon_links_with_segments(transactions):
    """Include the original debit segment or actual income segment in console reads."""
    links = addon_links(entry.pk for entry in transactions)
    debit_ids, income_ids = set(), set()
    for entry in transactions:
        link = links.get(entry.pk)
        if link is None or link['refund_id'] is not None or entry.tx_type not in (
            Transaction.TxType.PAY, Transaction.TxType.INCOME
        ):
            continue
        link['segment_id'] = None
        if entry.status != Transaction.Status.SUCCESS or entry.order_id not in (None, link['order_id']):
            continue
        if entry.tx_type == Transaction.TxType.PAY:
            debit_ids.add(entry.pk)
        else:
            income_ids.add(entry.pk)

    debits = OrderAddonPayment.objects.filter(
        buyer_transaction_id__in=debit_ids, intent__segment__attribution__order_id=F('intent__order_id'),
    ).values_list('buyer_transaction_id', 'pk', 'intent__segment_id')
    for tx_id, payment_id, segment_id in debits:
        if links[tx_id]['payment_id'] == payment_id:
            links[tx_id]['segment_id'] = segment_id

    # Each table is unique by income transaction, but conflicting tables are ambiguous.
    seen = set()
    for model in (OrderAddonSettlement, OrderSegmentAddonSettlement):
        income = model.objects.filter(income_transaction_id__in=income_ids).values_list(
            'income_transaction_id', 'payment_id', 'segment_id', 'segment__attribution__order_id',
        )
        for tx_id, payment_id, segment_id, order_id in income:
            link = links[tx_id]
            if tx_id in seen or payment_id != link['payment_id'] or order_id != link['order_id']:
                link['segment_id'] = None
            else:
                link['segment_id'] = segment_id
            seen.add(tx_id)
    return links
