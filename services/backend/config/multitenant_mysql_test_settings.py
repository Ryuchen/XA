"""Real MySQL tenant regression for local Docker and the historical preview."""
from copy import deepcopy
import os

if os.environ.get('XA_DOCKER_MYSQL_TESTS') == '1':
    from .container_test_settings import *  # noqa: F403

    if DATABASES['default']['HOST'] != 'db' or DATABASES['default']['USER'] != 'xa_test_docker':  # noqa: F405
        raise RuntimeError('Docker tenant tests must use the dedicated regression service and account.')
    ISOLATED_CONTROL_PLANE = True
    TEST_RUNNER = 'django.test.runner.DiscoverRunner'
    COMPLIANCE_ALLOW_BUILTIN_BOOTSTRAP = True
    _schemas = {'default': 'xa_test_docker_regression_control',
                'store_a': 'xa_test_stores_a_20261104', 'store_b': 'xa_test_stores_b_20261104'}
else:
    from .fronted_mysql_test_settings import *  # noqa: F403

    _schemas = {'default': 'xa_test_stores_a_20261104', 'store_b': 'xa_test_stores_b_20261104'}

_template = DATABASES['default']  # noqa: F405
DATABASES = {alias: deepcopy(_template) for alias in _schemas}
for _alias, _name in _schemas.items():
    DATABASES[_alias]['NAME'] = _name
    DATABASES[_alias]['TEST']['NAME'] = f'test_{_name}'

DATABASE_ROUTERS = ['stores.router.StoreRouter']
STORE_DATABASE_ALIASES = tuple(alias for alias in _schemas if alias != 'default')
STORE_CHANNEL_LAYER = {'BACKEND': 'channels.layers.InMemoryChannelLayer'}
CHANNEL_LAYERS = {'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}}
CACHES = {'default': {
    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    'KEY_FUNCTION': 'stores.cache.make_key',
}}
LOGIN_OTP_REQUIRED = False
LEGACY_FORCE_AUTH_COMPAT = False
CELERY_TASK_ALWAYS_EAGER = False
