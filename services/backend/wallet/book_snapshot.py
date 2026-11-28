"""Read the wallet book in one physical store snapshot."""
from contextlib import contextmanager

from club_accounts.models import LegacyAccountMap
from stores.db import connection, transaction
from .services import WalletAddressingError, get_wallet


@contextmanager
def read_wallet_book():
    if connection.vendor != 'mysql' or connection.in_atomic_block or not connection.get_autocommit():
        raise ValueError('钱包账本的只读快照需要独立 MySQL 连接')
    with connection.cursor() as cursor:
        cursor.execute('SELECT DATABASE()')
        if cursor.fetchone()[0] != connection.settings_dict['NAME']:
            raise ValueError('当前连接与门店数据库不一致')
        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
    with transaction.atomic():
        yield


def read_addressed_wallet(*, account, user):
    """Verify the existing wallet without creating it or changing its owner link."""
    wallet = get_wallet(account=account, user=user, create=False, bind_missing=False)
    if wallet is None or (wallet.account_id is None and not LegacyAccountMap.objects.filter(
            account=account, legacy_user_id=wallet.user_id).exists()):
        raise WalletAddressingError('钱包原归属待核对')
    return wallet
