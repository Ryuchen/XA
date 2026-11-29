"""Deployment-owned merchant credentials for the current store."""
import json
import re
from pathlib import Path

from django.conf import settings

from integrations.wechatpay_v3 import WeChatPayProtocolError, WeChatPayV3
from stores.context import StoreNotFound
from stores.hosts import host_store_slug, registered_store_hostname


NOTIFY_PATH = '/api/wallet/wechat-recharges/notify/'


class MerchantUnavailable(ValueError):
    pass


def load_merchant(store):
    if not store or not settings.WECHAT_RECHARGE_CREDENTIALS_FILE:
        raise MerchantUnavailable('本店微信收款尚未配置')
    try:
        credentials = json.loads(Path(settings.WECHAT_RECHARGE_CREDENTIALS_FILE).read_text())
        values = credentials[store.slug]
        mchid, appid = values['mchid'], values['appid']
        if (not re.fullmatch(r'[0-9]{6,32}', mchid) or not re.fullmatch(r'wx[A-Za-z0-9_-]{1,30}', appid)
                or any(other.get('mchid') == mchid for slug, other in credentials.items() if slug != store.slug)):
            raise ValueError('invalid merchant assignment')
        host = values.get('notify_host') or registered_store_hostname(store.slug)
        if not host or not re.fullmatch(r'[a-z0-9.-]+', host) or host_store_slug(host) != store.slug:
            raise ValueError('invalid merchant callback host')
        protocol = WeChatPayV3(app_id=appid, merchant_id=mchid, merchant_serial=values['serial'],
            merchant_private_key=Path(values['private_key_file']).read_bytes(), api_v3_key=values['api_v3_key'].encode(),
            platform_keys={key: Path(path).read_bytes() for key, path in values['platform_key_files'].items()})
    except (OSError, ValueError, TypeError, KeyError, AttributeError, StoreNotFound, WeChatPayProtocolError):
        raise MerchantUnavailable('本店微信收款配置待核对') from None
    return protocol, values.get('enabled') is True and appid == settings.WECHAT_H5_APPID, f'https://{host}{NOTIFY_PATH}'
