"""Receipt collisions and exclusive claims shared by wallet and store cards."""
from django.db.models import Q

from stores.context import current_store
from stores.db import transaction
from wallet.models import RechargeRecord, StoreReceiptClaim
from wallet.recharge_receipts import receipt_key
from wallet.wechat_recharge_models import WeChatRechargeIntent, WeChatRechargeReceipt


def reject_wallet_recharge_reference(trade_no):
    """Reject references associated with ordinary recharge in this store.

    Includes unposted WeChat receipts and original trade IDs retained from
    refund queries. Callers still need independent cash evidence and the
    shared receipt claim before posting.
    """
    if current_store() is None:
        raise ValueError('须在当前门店核对收款流水')
    if not isinstance(trade_no, str) or not trade_no.strip() or len(trade_no.strip()) > 64:
        raise ValueError('原收款流水号无效')
    reference = trade_no.strip()
    if (RechargeRecord.objects.filter(Q(receipt_key=receipt_key(reference)) | Q(trade_no__iexact=reference)).exists()
            or WeChatRechargeReceipt.objects.filter(transaction_id__iexact=reference).exists()
            or WeChatRechargeIntent.objects.filter(refund_transaction_id__iexact=reference).exists()):
        raise ValueError('该收款流水已登记为普通钱包充值，不能用于店存卡')

def claim_store_receipt(trade_no, *, purpose):
    """Claim the reference inside the caller's store transaction.

    Repeated same-purpose claims return False, not success; any caller must
    verify its actual posting and request receipt on replay. The claim is not
    authenticated cash evidence. It does not cover callers which bypass it.
    """
    if current_store() is None or not transaction.get_connection().in_atomic_block:
        raise ValueError('须在当前门店事务中登记收款归属')
    if purpose not in StoreReceiptClaim.Purpose.values:
        raise ValueError('收款用途无效')
    if not isinstance(trade_no, str) or not trade_no.strip() or len(trade_no.strip()) > 64:
        raise ValueError('原收款流水号无效')
    if purpose == StoreReceiptClaim.Purpose.CARD:
        reject_wallet_recharge_reference(trade_no)
    claim, created = StoreReceiptClaim.objects.get_or_create(receipt_key=receipt_key(trade_no),
                                                           defaults={'purpose': purpose})
    if claim.purpose != purpose:
        raise ValueError('该收款流水已登记为其他用途')
    return created
