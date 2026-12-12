"""隔离测试共用的 Channel 层、缓存、数据库与隔离构建器。

各 `*_test_settings.py` 原先各自抄一份同样的字典，抄漏一个键就会让某套测试
偷偷连上 Redis 或丢掉门店命名空间。这里只定义一次，settings 模块按需取用。

注意两种形状别混：`*_backend()` 给 `STORE_CHANNEL_LAYER`（单层后端），
`*_channel_layers()` 给 `CHANNEL_LAYERS`（Django 要的 `{'default': ...}`）。
"""
from copy import deepcopy
import importlib
import os
import tempfile
from urllib.parse import urlparse

FAST_MIGRATION_APP_LABELS = (
    'announcements',
    'audition',
    'banners',
    'chat',
    'club_accounts',
    'console',
    'coupons',
    'orders',
    'promotions',
    'site_messages',
    'support',
    'users',
    'wallet',
    'engagement',
)

# 保持 TemporaryDirectory 引用存活至进程结束，防止测试途中被 GC 提前清理。
_TEMP_MEDIA_DIRS = []


def fast_migration_modules():
    """快速单测禁用迁移脚本、直接按当前模型同步表结构。"""
    return {app: None for app in FAST_MIGRATION_APP_LABELS}


def in_memory_channel_backend():
    """单层内存 Channel 后端，配 `STORE_CHANNEL_LAYER` 用。"""
    return {'BACKEND': 'channels.layers.InMemoryChannelLayer'}


def in_memory_channel_layers():
    """Django `CHANNEL_LAYERS`：默认层直接用内存后端。"""
    return {'default': in_memory_channel_backend()}


def store_channel_layers():
    """Django `CHANNEL_LAYERS`：默认层走门店命名空间包装。"""
    return {'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}}


def redis_channel_backend(url, *, prefix):
    """单层带前缀的 Redis Channel 后端，仅用于显式隔离的真实传输验收。"""
    return {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {'hosts': [url], 'prefix': prefix},
    }


def redis_channel_layers(url, *, prefix):
    """Django `CHANNEL_LAYERS`：直连带前缀的隔离 Redis Channel。"""
    return {'default': redis_channel_backend(url, prefix=prefix)}


def store_redis_channel_layers(url, *, prefix):
    """Django `CHANNEL_LAYERS`：门店包装层下挂带前缀的隔离 Redis Channel。"""
    return {
        'default': {
            'BACKEND': 'stores.channels.StoreChannelLayer',
            'CONFIG': {
                'backend': 'channels_redis.core.RedisChannelLayer',
                'config': {'hosts': [url], 'prefix': prefix},
            },
        }
    }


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


def mysql_test_databases(
    schemas,
    *,
    user,
    password,
    host,
    port,
    connect_timeout=None,
    read_timeout=None,
    write_timeout=None,
):
    """按 `{alias: db_name}` 生成隔离 MySQL 测试连接字典。"""
    options = {'charset': 'utf8mb4', 'isolation_level': 'read committed'}
    if connect_timeout is not None:
        options['connect_timeout'] = connect_timeout
    if read_timeout is not None:
        options['read_timeout'] = read_timeout
    if write_timeout is not None:
        options['write_timeout'] = write_timeout
    databases = {}
    for alias, name in schemas.items():
        databases[alias] = {
            'ENGINE': 'django.db.backends.mysql',
            'NAME': name,
            'USER': user,
            'PASSWORD': password,
            'HOST': host,
            'PORT': str(port),
            'OPTIONS': dict(options),
            'TEST': {'NAME': f'test_{name}', 'CHARSET': 'utf8mb4'},
        }
    return databases


def clone_mysql_databases(template, schemas):
    """基于已有连接模板复制多别名 MySQL 配置并派生独立 `test_` 库名。"""
    databases = {alias: deepcopy(template) for alias in schemas}
    for alias, name in schemas.items():
        databases[alias]['NAME'] = name
        databases[alias]['TEST']['NAME'] = f'test_{name}'
    return databases


def in_memory_celery_settings():
    """单测内存 Celery 后端，避免触碰宿主机 Redis 队列。"""
    return {
        'CELERY_BROKER_URL': 'memory://',
        'CELERY_RESULT_BACKEND': 'cache+memory://',
    }


def plain_in_memory_isolation(*, cache_location=None, include_store_channel=True, include_celery=True):
    """单店/无多店路由的内存隔离预设：本地缓存 + 内存 Channel + 可选内存 Celery。"""
    settings_map = {
        'CHANNEL_LAYERS': in_memory_channel_layers(),
        'CACHES': plain_isolated_cache(location=cache_location),
    }
    if include_store_channel:
        settings_map['STORE_CHANNEL_LAYER'] = in_memory_channel_backend()
    if include_celery:
        settings_map.update(in_memory_celery_settings())
    return settings_map


def store_isolation_settings(
    store_aliases=('store_b',),
    *,
    include_cache=True,
    disable_legacy_auth=True,
    eager_celery=False,
    disable_external_webhooks=True,
):
    """多店隔离预设：StoreRouter + 门店命名空间 Channel/缓存 + 禁用外呼。"""
    settings_map = {
        'DATABASE_ROUTERS': ['stores.router.StoreRouter'],
        'STORE_DATABASE_ALIASES': tuple(store_aliases),
        'STORE_CHANNEL_LAYER': in_memory_channel_backend(),
        'CHANNEL_LAYERS': store_channel_layers(),
    }
    if include_cache:
        settings_map['CACHES'] = store_isolated_cache()
    if disable_legacy_auth:
        settings_map['LEGACY_FORCE_AUTH_COMPAT'] = False
    if eager_celery is not None:
        settings_map['CELERY_TASK_ALWAYS_EAGER'] = eager_celery
    if disable_external_webhooks:
        settings_map['KOOK_ENABLED'] = False
        settings_map['WECOM_DISPATCH_ENABLED'] = False
    return settings_map


def require_loopback_redis_url(env_var, error_message):
    """校验环境传入的回环地址带口令 Redis URL，防止连到默认外部实例。"""
    url = os.environ.get(env_var, '')
    parsed = urlparse(url)
    if parsed.scheme != 'redis' or parsed.hostname != '127.0.0.1' or not parsed.password or not parsed.port:
        raise RuntimeError(error_message)
    return url


def select_celery_beat_schedule(*names):
    """从生产 `CELERY_BEAT_SCHEDULE` 中精确摘出指定定时任务，避免误触发其他任务。"""
    production_schedule = importlib.import_module('config.settings').CELERY_BEAT_SCHEDULE
    return {name: production_schedule[name] for name in names}


def isolated_temp_media_root(prefix):
    """为当前测试进程分配独占临时媒体目录，不共享持久化媒体卷。"""
    temp_dir = tempfile.TemporaryDirectory(prefix=prefix)
    _TEMP_MEDIA_DIRS.append(temp_dir)
    return temp_dir.name
