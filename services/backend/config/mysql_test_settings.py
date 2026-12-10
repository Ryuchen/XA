"""Independent MySQL acceptance database, preserving real migrations and row locks.

Only explicitly named test databases are allowed. The four-alias layout mirrors
migration_test_settings.py so that tests/routing referencing store_a, store_b,
and store_new resolve under MySQL settings.
"""
import os
from copy import deepcopy

from django.core.exceptions import ImproperlyConfigured

from .migration_test_settings import *  # noqa: F403

_database_name = os.environ.get('XA_TEST_MYSQL_DATABASE', 'xa_test_release')
if not _database_name.startswith('xa_test_') or not _database_name.replace('_', '').isalnum():
    raise ImproperlyConfigured('XA_TEST_MYSQL_DATABASE must be a test database name starting with xa_test_')

# Template for per-alias MySQL connections.
_template = {
    'ENGINE': 'django.db.backends.mysql',
    'USER': os.environ.get('XA_TEST_MYSQL_USER', 'xa_test'),
    'PASSWORD': os.environ.get('XA_TEST_MYSQL_PASSWORD', ''),
    'HOST': os.environ.get('XA_TEST_MYSQL_HOST', '127.0.0.1'),
    'PORT': os.environ.get('XA_TEST_MYSQL_PORT', '13306'),
    'OPTIONS': {'charset': 'utf8mb4', 'isolation_level': 'read committed'},
}

# Four-alias layout: default (control), store_a, store_b, store_new.
# Each alias gets a distinct isolated test database name derived from the base name.
_schemas = {
    'default': _database_name,
    'store_a': f'{_database_name}_store_a',
    'store_b': f'{_database_name}_store_b',
    'store_new': f'{_database_name}_store_new',
}

DATABASES = {}
for _alias, _name in _schemas.items():
    _config = deepcopy(_template)
    _config['NAME'] = _name
    _config['TEST'] = {'NAME': f'test_{_name}', 'CHARSET': 'utf8mb4'}
    DATABASES[_alias] = _config

DATABASE_ROUTERS = ['stores.router.StoreRouter']
STORE_DATABASE_ALIASES = ('store_a', 'store_b', 'store_new')
