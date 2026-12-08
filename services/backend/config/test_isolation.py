"""隔离测试共用的 Channel 层与缓存口径。

各 `*_test_settings.py` 原先各自抄一份同样的字典，抄漏一个键就会让某套测试
偷偷连上 Redis 或丢掉门店命名空间。这里只定义一次，settings 模块按需取用。

注意两种形状别混：`*_backend()` 给 `STORE_CHANNEL_LAYER`（单层后端），
`*_channel_layers()` 给 `CHANNEL_LAYERS`（Django 要的 `{'default': ...}`）。
"""


def in_memory_channel_backend():
    """单层内存 Channel 后端，配 `STORE_CHANNEL_LAYER` 用。"""
    return {'BACKEND': 'channels.layers.InMemoryChannelLayer'}


def in_memory_channel_layers():
    """Django `CHANNEL_LAYERS`：默认层直接用内存后端。"""
    return {'default': in_memory_channel_backend()}


def store_channel_layers():
    """Django `CHANNEL_LAYERS`：默认层走门店命名空间包装。"""
    return {'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}}


def store_isolated_cache():
    """按门店前缀生成 cache key 的本地缓存，测试不共享 Redis。"""
    return {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                        'KEY_FUNCTION': 'stores.cache.make_key'}}


def plain_isolated_cache(*, location=None):
    """单店测试用的本地缓存，不做门店前缀。

    `location` 只用于给不同 settings 起不同缓存名，避免同进程内多套配置串用。
    """
    backend = {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}
    if location:
        backend['LOCATION'] = location
    return {'default': backend}


def sqlite_memory_databases(*aliases):
    """测试库一律用内存 SQLite；别名数量按场景给，形状只在这一处定。"""
    return {alias: {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'} for alias in aliases}
