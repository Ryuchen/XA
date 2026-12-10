"""Fast two-store isolation tests; no persistent databases or services."""
from config.test_isolation import sqlite_memory_databases, store_isolation_settings
from config.test_settings import *  # noqa: F403

DATABASES = sqlite_memory_databases('default', 'store_b')
globals().update(
    store_isolation_settings(
        ('store_b',),
        include_cache=False,
        disable_legacy_auth=False,
        eager_celery=None,
        disable_external_webhooks=False,
    )
)
