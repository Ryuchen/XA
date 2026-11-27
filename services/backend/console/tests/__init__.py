def __getattr__(name):
    """Keep historical explicit console.tests.<Class> test labels usable."""
    if name.endswith('Test'):
        from . import test_admin_api
        return getattr(test_admin_api, name)
    raise AttributeError(name)
