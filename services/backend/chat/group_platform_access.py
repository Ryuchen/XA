"""Use the platform's independent store-management authority for group access."""
from django.db import transaction as directory_transaction
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from stores.context import store_context
from stores.db import transaction
from stores.dynamic_database import store_connection_ready
from stores.models import Store
from stores.platform_accounts import _locked_actor
from stores.platform_permissions import platform_may

from .group_authorization import GroupRequestConflict, lock_policy, request_value
from .group_models import StoreUserGroupAccess


class GroupAccessUnavailable(APIException):
    status_code = 503
    default_code = 'store_group_access_unavailable'
    default_detail = '门店用户群开通结果待核，请核对后使用原请求编号重试'


def _lock_access_store(token, store_id):
    actor = _locked_actor(token)
    if not platform_may(actor, 'stores:manage'):
        raise PermissionDenied('需要平台门店管理授权')
    store = Store.objects.select_for_update().filter(pk=store_id).first()
    if store is None:
        raise NotFound('门店不存在')
    if not store_connection_ready(store):
        raise GroupAccessUnavailable('门店业务库尚无法核验，请稍后重试')
    return actor, store


@directory_transaction.atomic(using='default')
def read_store_access(token, store_id):
    _, store = _lock_access_store(token, store_id)
    with store_context(store), transaction.atomic():
        access = lock_policy() or StoreUserGroupAccess(store_slug=store.slug)
        return {'enabled': access.enabled, 'version': access.version}


@directory_transaction.atomic(using='default')
def change_store_access(token, store_id, client_request_id, *, enabled):
    request_id = request_value(client_request_id, 'client_request_id', 64)
    actor, store = _lock_access_store(token, store_id)
    with store_context(store), transaction.atomic():
        StoreUserGroupAccess.objects.get_or_create(store_slug=store.slug)
        access = lock_policy()
        original = access.changes.filter(platform_account_id=actor.pk, client_request_id=request_id).first()
        if original:
            if original.client_request_id != request_id or original.enabled != enabled:
                raise GroupRequestConflict()
            return original
        changed = access.enabled != enabled
        if changed:
            access.enabled = enabled
            access.version += 1
            access.save(update_fields=['enabled', 'version'])
        # The authoritative audit and policy commit in the same store transaction.
        return access.changes.create(platform_account_id=actor.pk, client_request_id=request_id,
                                     enabled=enabled, version=access.version, changed=changed)
