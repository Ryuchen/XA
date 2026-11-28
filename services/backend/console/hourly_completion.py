"""Manage the store's booked-hour early-completion threshold."""
import json
from collections.abc import Mapping

from rest_framework.response import Response
from rest_framework.views import APIView

from orders.early_completion_hours import CONFIG_KEY, current_rules, threshold_rules
from orders.reservation_pricing import HOUR_SECONDS
from orders.settlement import SettlementError
from stores.db import transaction
from wallet.models import SystemConfig

from .models import AdminAuditLog
from .permissions import IsConsoleUser, get_account_permissions


class HourlyCompletionConfigView(APIView):
    permission_classes = [IsConsoleUser]

    def get(self, request):
        if not {'order:view', 'dictionary:view', 'dictionary:edit'}.intersection(get_account_permissions(request.account)):
            return Response({'code': 403, 'msg': '无权查看小时单取整门槛'}, status=403)
        try:
            return Response({'code': 0, 'data': current_rules()})
        except SettlementError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)

    @transaction.atomic
    def put(self, request):
        if 'dictionary:edit' not in get_account_permissions(request.account):
            return Response({'code': 403, 'msg': '无权修改小时单取整门槛'}, status=403)
        if not isinstance(request.data, Mapping) or set(request.data) != {'threshold_seconds', 'version'}:
            return Response({'code': 400, 'msg': '请提交取整门槛秒数及配置版本'}, status=400)
        seconds, version = request.data['threshold_seconds'], request.data['version']
        if type(seconds) is not int or not 0 < seconds < HOUR_SECONDS or type(version) is not int or version < 0:
            return Response({'code': 400, 'msg': '门槛须为一小时内的正整数秒，版本须为非负整数'}, status=400)
        data = {'threshold_seconds': seconds, 'version': version + 1}
        encoded = json.dumps(data, separators=(',', ':'))
        row = SystemConfig.objects.select_for_update().filter(key=CONFIG_KEY).first()
        if row is None and not version:
            row, created = SystemConfig.objects.get_or_create(key=CONFIG_KEY,
                defaults={'value': encoded, 'remark': '预约小时单提前完成的取整门槛'})
        else:
            created = False
        try:
            old = threshold_rules(row.value if row and not created else None)
        except SettlementError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        if old['version'] != version:
            return Response({'code': 409, 'msg': '取整门槛已变化，请刷新后重新核对'}, status=409)
        if not created:
            row.value = encoded
            row.save(update_fields=['value', 'updated_at'])
        AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=request.account,
            operator_name=(request.account.nickname or request.account.username)[:150], method='PUT',
            path=request.path[:255], resource='hourly-completion', object_id=str(row.pk),
            request_body={'before': old, 'after': data}, status_code=200)
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': data})
