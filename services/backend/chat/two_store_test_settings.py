"""Fast two-store isolation tests; no persistent databases or services."""
from config.test_settings import *  # noqa: F403
from config.test_isolation import in_memory_channel_backend, sqlite_memory_databases, store_channel_layers

DATABASES = sqlite_memory_databases('default', 'store_b')
DATABASE_ROUTERS = ['stores.router.StoreRouter']
STORE_DATABASE_ALIASES = ('store_b',)
STORE_CHANNEL_LAYER = in_memory_channel_backend()
CHANNEL_LAYERS = store_channel_layers()
