from django.apps import AppConfig


class ChatConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'chat'
    verbose_name = '在线客服'

    def ready(self):
        from . import media_access  # noqa: F401  登记私有媒体读取判定
