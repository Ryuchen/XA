"""私有媒体「谁可以看」的登记处。

签发链接和提供文件的机制留在 ``common.private_media``；
「这个账号能不能看这个文件」由文件所属的业务 app 自己决定，
在这里按模型登记。``common`` 因此不再 import 业务 app。
"""
from django.core.exceptions import ImproperlyConfigured

_READERS = {}


def register_readers(readers):
    """登记 ``{'app.model': 读取判定函数}``；重复登记同一函数视为幂等。"""
    conflicts = []
    for label, reader in readers.items():
        if not callable(reader):
            raise ImproperlyConfigured(f'media reader for {label} is not callable')
        registered = _READERS.get(label)
        if registered is not None and registered is not reader:
            conflicts.append(label)
            continue
        _READERS[label] = reader
    if conflicts:
        raise ImproperlyConfigured(
            f'media reader already registered for: {", ".join(sorted(conflicts))}')


def reader_for(label):
    """返回该模型的读取判定函数；未登记返回 ``None``（调用方按拒绝处理）。"""
    return _READERS.get(label)


def registered_labels():
    return frozenset(_READERS)