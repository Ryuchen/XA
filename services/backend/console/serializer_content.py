"""内容安全检查（内容类型、保留名、审核记录），序列化器与目录初始化共用。"""



def _check_content_field(serializer, field, value, *, allow_reserved=False):
    from common.compliance import check_content
    result = check_content(field, value, allow_reserved=allow_reserved)
    if result is not None:
        if not hasattr(serializer, '_compliance_results'):
            serializer._compliance_results = {}
        serializer._compliance_results[field] = result
    return value


def _official_name_allowed(serializer):
    from .permissions import get_account_permissions
    request = serializer.context.get('request')
    account = getattr(request, 'account', None) if request is not None else None
    return bool(account is not None and 'content:official_name' in get_account_permissions(account))


def _record_content_field(serializer, content_type, instance, field):
    from common.compliance import record_content_receipt, store_actor_from_request
    request = serializer.context.get('request')
    account = getattr(request, 'account', None) if request is not None else None
    actor_type, actor_id, actor_label = store_actor_from_request(request) if request is not None else ('SYSTEM', '', '')
    result = getattr(serializer, '_compliance_results', {}).get(field)
    if result is None:
        return
    record_content_receipt(content_type, instance.pk, field, result, actor_account=account,
                           actor_type=actor_type, actor_id=actor_id, actor_label=actor_label)
