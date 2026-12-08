from django.apps import AppConfig


class OrdersConfig(AppConfig):
    name = 'orders'

    def ready(self):
        from . import media_access  # noqa: F401  登记私有媒体读取判定
