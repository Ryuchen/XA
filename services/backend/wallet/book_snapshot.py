"""Read the wallet book in one physical store snapshot."""
from contextlib import contextmanager

from stores.db import connection, transaction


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
