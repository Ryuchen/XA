"""Private drafts for the authenticated provider in the active store context."""
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.fields import CharField

from club_accounts.models import ClubAccount
from stores.context import current_store
from stores.db import transaction

from .models import ProviderFeedDraft, ProviderFeedReviewRequest


class DraftRequestConflict(APIException):
    status_code = 409
    default_code = 'PROVIDER_FEED_DRAFT_REQUEST_CONFLICT'
    default_detail = '请求编号已用于其他内容或账号周期'


class DraftVersionConflict(APIException):
    status_code = 409
    default_code = 'PROVIDER_FEED_DRAFT_VERSION_CONFLICT'
    default_detail = '草稿已有新版本，请刷新后再申请审核'


def _eligible_provider(account):
    store = current_store()
    if (store is None or not store.is_active or not isinstance(account, ClubAccount)
            or account.account_type != ClubAccount.AccountType.PROVIDER
            or account._state.adding or account._state.db != store.database_alias):
        raise PermissionDenied('无法核验本店陪玩账号')
    # AccountBan atomically disables both login and account activity.
    return ClubAccount.objects.filter(
        pk=account.pk, business_cycle=account.business_cycle, account_type=ClubAccount.AccountType.PROVIDER,
        license_membership_active=True, is_active=True, can_login=True, can_view=True,
    )


def _lock_provider(accounts):
    account = accounts.select_for_update().first()
    if account is None:
        raise PermissionDenied('本店陪玩账号不可用')
    return account


def _validated_text(value, *, field, max_length):
    if not isinstance(value, str):
        raise ValidationError({field: '必须是文本'})
    try:
        return CharField(max_length=max_length).run_validation(value)
    except ValidationError as exc:
        raise ValidationError({field: exc.detail}) from exc


def submit_draft(account: ClubAccount, *, text: str, client_request_id: str) -> int:
    """Return the same draft ID for a retry of the original submission."""
    accounts = _eligible_provider(account)
    text = _validated_text(text, field='text', max_length=ProviderFeedDraft.MAX_TEXT_LENGTH)
    request_id = _validated_text(
        client_request_id, field='client_request_id', max_length=ProviderFeedDraft.MAX_REQUEST_ID_LENGTH,
    )
    with transaction.atomic():
        author = _lock_provider(accounts)
        draft, _ = ProviderFeedDraft.objects.get_or_create(
            author=author, client_request_id=request_id,
            defaults={'business_cycle': author.business_cycle, 'text': text},
        )
        if (draft.client_request_id != request_id or draft.text != text
                or draft.business_cycle != author.business_cycle):
            raise DraftRequestConflict()
        return draft.pk


def _visible_drafts(accounts, business_cycle):
    return ProviderFeedDraft.objects.filter(
        author__in=accounts, business_cycle=business_cycle, withdrawn_at__isnull=True,
    )


def get_draft(account: ClubAccount, draft_id: int) -> ProviderFeedDraft:
    accounts = _eligible_provider(account)
    draft = _visible_drafts(accounts, account.business_cycle).filter(pk=draft_id).first()
    if draft is None:
        if not accounts.exists():
            raise PermissionDenied('本店陪玩账号不可用')
        raise NotFound('草稿不存在或已撤回')
    return draft


def withdraw_draft(account: ClubAccount, draft_id: int):
    """Preserve the original withdrawal time across retries."""
    accounts = _eligible_provider(account)
    with transaction.atomic():
        # The author lock serializes draft writes with one another and with bans.
        author = _lock_provider(accounts)
        draft = ProviderFeedDraft.objects.filter(
            pk=draft_id, author_id=author.pk, business_cycle=author.business_cycle,
        ).first()
        if draft is None:
            raise NotFound('草稿不存在或已撤回')
        if draft.withdrawn_at is None:
            draft.withdrawn_at = timezone.now()
            draft.save(update_fields=['withdrawn_at'])
        return draft.withdrawn_at


def request_draft_review(account: ClubAccount, draft_id: int, *, draft_version: int,
                         client_request_id: str) -> ProviderFeedReviewRequest:
    accounts = _eligible_provider(account)
    if type(draft_version) is not int or draft_version < 1:
        raise ValidationError({'draft_version': '草稿版本号必须为正整数'})
    request_id = _validated_text(
        client_request_id, field='client_request_id', max_length=ProviderFeedDraft.MAX_REQUEST_ID_LENGTH,
    )
    with transaction.atomic():
        author = _lock_provider(accounts)
        draft = ProviderFeedDraft.objects.select_for_update().filter(
            pk=draft_id, author=author, business_cycle=author.business_cycle, withdrawn_at__isnull=True,
        ).first()
        if draft is None:
            raise NotFound('草稿不存在或已撤回')
        if draft_version != draft.version:
            raise DraftVersionConflict()

        review, _ = ProviderFeedReviewRequest.objects.get_or_create(
            author=author, client_request_id=request_id,
            defaults={'draft': draft, 'draft_version': draft.version, 'submitted_text': draft.text},
        )
        if (review.client_request_id != request_id or review.draft_id != draft.pk
                or review.draft_version != draft.version or review.submitted_text != draft.text):
            raise DraftRequestConflict('请求编号已用于其他审核申请')
        return review


def get_draft_review(account: ClubAccount, draft_id: int, review_id: int) -> ProviderFeedReviewRequest:
    accounts = _eligible_provider(account)
    review = ProviderFeedReviewRequest.objects.select_related('draft').filter(
        pk=review_id, draft_id=draft_id, author_id=account.pk,
        draft__in=_visible_drafts(accounts, account.business_cycle), draft_version=F('draft__version'),
    ).first()
    if review is None or review.submitted_text != review.draft.text:
        if not accounts.exists():
            raise PermissionDenied('本店陪玩账号不可用')
        raise NotFound('审核申请不存在或已失效')
    return review
