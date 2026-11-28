"""Give wallet writers a shared store lock before taking business row locks."""
from django.conf import settings
from django.db import DatabaseError
from rest_framework.exceptions import APIException

from stores.context import current_database, current_store
from stores.db import transaction
from .models import WalletBookWriteGate


class WalletBookWritePaused(APIException):
    status_code = 503
    default_code = 'WALLET_BOOK_WRITE_PAUSED'
    default_detail = '门店钱包正在切换记账单位，请稍后按原请求编号重试'


class WalletBookGateUnavailable(APIException):
    status_code = 503
    default_code = 'WALLET_BOOK_GATE_UNAVAILABLE'
    default_detail = '门店钱包写入状态暂不可核对，请稍后重试'


def lock_wallet_book_gate(*, exclusive):
    store, alias = current_store(), current_database()
    if (not store or store.database_alias != alias or alias == 'default'
            or not settings.ISOLATED_CONTROL_PLANE):
        raise WalletBookGateUnavailable()
    connection = transaction.get_connection()
    if connection.alias != alias or connection.vendor != 'mysql' or not connection.in_atomic_block:
        raise WalletBookGateUnavailable()
    table = connection.ops.quote_name(WalletBookWriteGate._meta.db_table)
    lock = 'FOR UPDATE' if exclusive else 'LOCK IN SHARE MODE'
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT paused, pause_request_id FROM {table} WHERE id = %s {lock}', [1])
        gate = cursor.fetchone()
    if gate is None:
        raise WalletBookGateUnavailable()
    return bool(gate[0]), gate[1]


def admit_wallet_write():
    """Keep the shared lock until the caller commits or rolls back its write."""
    if not settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        return
    try:
        paused, _request_id = lock_wallet_book_gate(exclusive=False)
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    if paused:
        raise WalletBookWritePaused()
