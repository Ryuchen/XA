"""Duplicate-aware header parsing for signed WeChat callbacks."""
import re

MAX_BODY_BYTES = 2 * 1024 * 1024
_SERIAL = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
_NONCE = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
_SIGNATURE = re.compile(r'[A-Za-z0-9+/=]{1,1024}\Z')
_FIELDS = (b'wechatpay-serial', b'wechatpay-timestamp', b'wechatpay-nonce', b'wechatpay-signature')



def raw_signed_headers(request):
    # WSGI loses duplicate-header information. Never infer uniqueness from it.
    scope = getattr(request, 'scope', None)
    if not isinstance(scope, dict) or not isinstance(scope.get('headers'), list):
        raise ValueError('raw ASGI headers required')
    found = {}
    lengths = []
    for item in scope['headers']:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError('invalid header')
        name, value = item
        if not isinstance(name, bytes) or not isinstance(value, bytes):
            raise ValueError('invalid header')
        name = name.lower()
        if name == b'content-length':
            lengths.append(value)
        if name in _FIELDS:
            if name in found:
                raise ValueError('duplicate signed header')
            found[name] = value.decode('ascii')
    if len(lengths) > 1:
        raise ValueError('duplicate content length')
    if lengths:
        length = lengths[0]
        if not length.isdigit() or len(length) > 9 or int(length) > MAX_BODY_BYTES:
            raise ValueError('invalid content length')
    if set(found) != set(_FIELDS):
        raise ValueError('missing signed header')
    serial = found[b'wechatpay-serial']
    timestamp = found[b'wechatpay-timestamp']
    nonce = found[b'wechatpay-nonce']
    signature = found[b'wechatpay-signature']
    if (not _SERIAL.fullmatch(serial) or not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) > 12
            or not _NONCE.fullmatch(nonce) or not _SIGNATURE.fullmatch(signature)):
        raise ValueError('invalid signed header')
    return {key.decode('ascii'): value for key, value in found.items()}, (int(lengths[0]) if lengths else None)
