"""Two disposable databases; all business logic and migrations execute normally."""
from .migration_test_settings import *  # noqa: F403
from config.test_isolation import (
    in_memory_channel_backend, sqlite_memory_databases, store_channel_layers, store_isolated_cache)


DATABASES = sqlite_memory_databases('default', 'store_b')
DATABASE_ROUTERS = ['stores.router.StoreRouter']
STORE_DATABASE_ALIASES = ('store_b',)
STORE_CHANNEL_LAYER = in_memory_channel_backend()
CHANNEL_LAYERS = store_channel_layers()
CACHES = store_isolated_cache()
LEGACY_FORCE_AUTH_COMPAT = False
CELERY_TASK_ALWAYS_EAGER = False
KOOK_ENABLED = False
WECOM_DISPATCH_ENABLED = False
