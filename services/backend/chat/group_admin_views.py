"""Write endpoints for platform and store administrators."""
from collections.abc import Mapping

from django.db import DatabaseError, InterfaceError
from django.db.models import F
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from console.pagination import ConsolePagination
from console.permissions import IsConsoleUser
from engagement.models import ClubContent
from stores.hosts import is_admin_host
from stores.platform_accounts import AccountChangeError
from stores.platform_auth import IsPlatformAuthenticated, PlatformAuthentication

from .group_authorization import authorized_group_read, change_staff_grant, staff_grant_status
from .group_models import StoreUserGroup, StoreUserGroupMember
from .group_platform_access import GroupAccessUnavailable, change_store_access, read_store_access
from .store_user_groups import (add_group_member, create_group, current_group_members, group_member_target,
                                remove_group_member, stage_activity_campaign)


class GroupRequest(serializers.Serializer):
    client_request_id = serializers.CharField(max_length=64)


class AccessRequest(GroupRequest):
    enabled = serializers.BooleanField()


class GroupCreateRequest(GroupRequest):
    name = serializers.CharField(max_length=80)


class AccountRequest(GroupRequest):
    account_no = serializers.CharField(max_length=32)
    business_cycle = serializers.IntegerField(min_value=1, max_value=2**31 - 1)


class StaffGrantRequest(AccountRequest):
    enabled = serializers.BooleanField()


class AddMemberRequest(AccountRequest):
    account_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class CampaignRequest(GroupRequest):
    activity_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


def _validated(request, serializer_type):
    serializer = serializer_type(data=request.data)
    if isinstance(request.data, Mapping) and set(request.data) - serializer.fields.keys():
        raise ValidationError('请求包含不支持的字段')
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _account_identity(account, **fields):
    return Response({'code': 0, 'data': {'account_id': account.pk, 'account_no': account.account_no,
                                        'business_cycle': account.business_cycle, **fields}},
                    headers={'Cache-Control': 'private, no-store'})


def _group_page(request, rows):
    paginator = ConsolePagination()
    page = paginator.paginate_queryset(rows, request)
    response = paginator.get_paginated_response(page)
    response['Cache-Control'] = 'private, no-store'
    return response


class IsCurrentGroupStaff(IsConsoleUser):
    def has_permission(self, request, view):
        return (super().has_permission(request, view) and request.auth is not None
                and request.auth.get('business_cycle') == request.account.business_cycle)


class PlatformGroupAccessView(APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]
    parser_classes = [JSONParser]

    def get(self, request, pk):
        if not is_admin_host(request.get_host()):
            raise PermissionDenied('请使用平台后台管理入口')
        try:
            data = read_store_access(request.auth, pk)
        except AccountChangeError as exc:
            return Response({'code': exc.status, 'msg': str(exc)}, status=exc.status)
        except (DatabaseError, InterfaceError, ValueError) as exc:
            raise GroupAccessUnavailable('暂时无法核验门店用户群开通状态，请稍后重试') from exc
        return Response({'code': 0, 'data': data}, headers={'Cache-Control': 'private, no-store'})

    def post(self, request, pk):
        if not is_admin_host(request.get_host()):
            raise PermissionDenied('请使用平台后台管理入口')
        data = _validated(request, AccessRequest)
        try:
            result = change_store_access(request.auth, pk, **data)
        except AccountChangeError as exc:
            return Response({'code': exc.status, 'msg': str(exc)}, status=exc.status)
        except (DatabaseError, InterfaceError, ValueError) as exc:
            raise GroupAccessUnavailable() from exc
        return Response({'code': 0, 'data': {'id': result.pk, 'enabled': result.enabled,
                                            'version': result.version, 'changed': result.changed}})


class StoreGroupWriteView(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated, IsCurrentGroupStaff]
    parser_classes = [JSONParser]

    def handle_exception(self, exc):
        if isinstance(exc, (DatabaseError, InterfaceError)):
            exc = GroupAccessUnavailable('本店用户群操作结果待核，请使用原请求编号重试')
        return super().handle_exception(exc)


class StaffGroupGrantView(StoreGroupWriteView):
    def get(self, request, account_id):
        staff, enabled = staff_grant_status(request.account, account_id)
        return _account_identity(staff, enabled=enabled)

    def post(self, request, account_id):
        data = _validated(request, StaffGrantRequest)
        staff = ClubAccount.objects.filter(pk=account_id).first()
        grant = change_staff_grant(request.account, staff, **data)
        return Response({'code': 0, 'data': {'id': grant.pk, 'account_id': grant.staff_id,
                                            'enabled': grant.enabled, 'changed': grant.changed}})


class GroupCreateView(StoreGroupWriteView):
    def get(self, request):
        with authorized_group_read(request.account):
            groups = StoreUserGroup.objects.order_by('-pk').values('id', 'name')
            return _group_page(request, groups)

    def post(self, request):
        result = create_group(request.account, **_validated(request, GroupCreateRequest))
        return Response({'code': 0, 'data': {'group_id': result.group_id, 'id': result.pk}})


class GroupMemberAddView(StoreGroupWriteView):
    def get(self, request, group_id):
        ids = request.query_params.getlist('account_id')
        numbers = request.query_params.getlist('account_no')
        if not ids and not numbers:
            with authorized_group_read(request.account):
                group = StoreUserGroup.objects.filter(pk=group_id).first()
                if group is None:
                    raise NotFound('本店找不到该群')
                members = current_group_members(group).order_by('pk').values(
                    'account_id', 'account_no', 'business_cycle', member_id=F('pk'),
                )
                return _group_page(request, members)
        if len(ids) + len(numbers) != 1:
            field = 'account_no' if numbers else 'account_id'
            raise ValidationError({field: '请指定一个老板账号'})
        if numbers:
            lookup = {'account_no': serializers.CharField(max_length=32).run_validation(numbers[0])}
        else:
            account_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(ids[0])
            lookup = {'account_id': account_id}
        group = StoreUserGroup.objects.filter(pk=group_id).first()
        account, member_id = group_member_target(request.account, group, **lookup)
        if numbers:
            return _account_identity(account)
        return _account_identity(account, member_id=member_id)

    def post(self, request, group_id):
        data = _validated(request, AddMemberRequest)
        account = ClubAccount.objects.filter(pk=data.pop('account_id')).first()
        group = StoreUserGroup.objects.filter(pk=group_id).first()
        result = add_group_member(request.account, group, account, **data)
        return Response({'code': 0, 'data': {'member_id': result.member_id, 'id': result.pk,
                                            'changed': result.changed}})


class GroupMemberRemoveView(StoreGroupWriteView):
    def post(self, request, group_id, member_id):
        data = _validated(request, GroupRequest)
        group = StoreUserGroup.objects.filter(pk=group_id).first()
        member = StoreUserGroupMember.objects.filter(group_id=group_id, pk=member_id).first()
        result = remove_group_member(request.account, group, member, **data)
        return Response({'code': 0, 'data': {'member_id': result.member_id, 'id': result.pk,
                                            'changed': result.changed}})


class GroupCampaignView(StoreGroupWriteView):
    def post(self, request, group_id):
        data = _validated(request, CampaignRequest)
        group = StoreUserGroup.objects.filter(pk=group_id).first()
        activity = ClubContent.objects.filter(pk=data.pop('activity_id')).first()
        campaign = stage_activity_campaign(request.account, group, activity, **data)
        return Response({'code': 0, 'data': {'campaign_id': campaign.pk}})
