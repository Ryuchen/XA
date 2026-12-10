"""Fast schema-sync checks; the separate full-migration test remains required."""
from .isolated_control_test_settings import *  # noqa: F403
from .test_isolation import fast_migration_modules

MIGRATION_MODULES = fast_migration_modules()
