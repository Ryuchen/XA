"""Fast two-database quota regression; the full migration run is separate."""
from .multitenant_test_settings import *  # noqa: F403
from .test_isolation import fast_migration_modules

MIGRATION_MODULES = fast_migration_modules()
