"""The signed-in boss's current user groups and own received activity notices."""

from django.db.models import Exists, F, OuterRef
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from site_messages.models import Message
from stores.context import current_store
from stores.db import transaction

from .group_authorization import lock_policy
from .group_models import StoreUserGroup, StoreUserGroupCampaignRecipient, StoreUserGroupMember
from .sessions import ChatMembershipChanged, lock_chat_account


class IsGroupBoss(IsClubAccountAuthenticated):
    message = '请使用本店老板账号查看本人用户群'

    def has_permission(self, request, view):
        account = getattr(request, 'account', None)
        store = current_store()
        return (store is not None and store.is_active and account is not None
                and account._state.db == store.database_alias and account.account_type == ClubAccount.AccountType.BOSS
                and super().has_permission(request, view))


def _page(queryset, page, page_size):
    total = queryset.count()
    start = (page - 1) * page_size
    items = list(queryset[start:start + page_size]) if start < total else []
    return {'items': items, 'total': total, 'has_more': start + page_size < total}


class OwnStoreUserGroupsView(APIView):
    permission_classes = [IsGroupBoss]

    @transaction.atomic
    def get(self, request):
        policy = lock_policy()
        try:
            account = lock_chat_account(request.account)
        except ClubAccount.DoesNotExist as exc:
            raise ChatMembershipChanged() from exc
        if not account.can_view:
            raise PermissionDenied('当前账号不可查看用户群')

        try:
            page = max(1, int(request.query_params.get('page', 1)))
            page_size = max(1, min(100, int(request.query_params.get('page_size', 20))))
        except (TypeError, ValueError):
            page, page_size = 1, 20

        current_admission = StoreUserGroupMember.objects.filter(
            group_id=OuterRef('pk'), account=account, account_type=account.account_type,
            account_no=account.account_no, business_cycle=account.business_cycle, removed_at__isnull=True,
        )
        groups = StoreUserGroup.objects.none()
        if policy and policy.enabled:
            groups = StoreUserGroup.objects.filter(Exists(current_admission), campaigns_enabled=True).order_by('-pk')
        own_receipt = StoreUserGroupCampaignRecipient.objects.filter(
            message_id=OuterRef('pk'), completed_at__isnull=False, account_id=account.pk,
            member__account=account, member__account_type=account.account_type,
            member__business_cycle=OuterRef('recipient_business_cycle'),
            member__group_id=F('campaign__operation__group_id'),
        )
        messages = Message.objects.filter(
            Exists(own_receipt), recipient_account=account, type=Message.Type.PROMOTION,
            recipient_business_cycle__lte=account.business_cycle,
        ).order_by('-created_at', '-pk').only('id', 'title', 'created_at', 'recipient_business_cycle')

        receipts = _page(messages, page, page_size)
        receipts['items'] = [
            {'message_id': message.pk, 'title': message.title, 'received_at': message.created_at,
             'cycle_relation': 'CURRENT' if message.recipient_business_cycle == account.business_cycle else 'PREVIOUS'}
            for message in receipts['items']
        ]
        return Response({'code': 0, 'data': {
            'groups': _page(groups.values('id', 'name'), page, page_size), 'activity_receipts': receipts,
            'page': page, 'page_size': page_size,
        }}, headers={'Cache-Control': 'private, no-store'})
