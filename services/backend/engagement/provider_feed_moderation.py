"""Store-local delegation, review decisions and immutable publication evidence."""
import hashlib
import json
from contextlib import nullcontext

from django.db import DatabaseError, InterfaceError, transaction as directory_transaction
from django.db.models import F
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from club_accounts.models import ClubAccount
from common.compliance import (
    PROVIDER_FEED_TEXT, ComplianceUnavailable, ComplianceViolation, actor_label_for_account,
    check_content, record_content_receipt,
)
from console.models import AdminAuditLog, AdminMembership
from stores.context import current_store
from stores.db import transaction
from stores.models import StoreProvisioningClaim

from .db_conflict import api_lock_conflict
from .models import (
    ProviderFeedDraft, ProviderFeedModerationAction, ProviderFeedModerationGrant,
    ProviderFeedPublication, ProviderFeedReviewRequest,
)


Kind = ProviderFeedModerationAction.Kind
GRANT_ACTIONS = (Kind.GRANT, Kind.REVOKE)
REVIEW_ACTIONS = (Kind.APPROVE, Kind.REJECT)
CONTENT_TYPE = 'provider_feed_review'


class ModerationConflict(APIException):
    status_code = 409
    default_code = 'PROVIDER_FEED_MODERATION_CONFLICT'


class ModerationUnavailable(APIException):
    status_code = 503
    default_code = 'PROVIDER_FEED_MODERATION_UNAVAILABLE'
    default_detail = '动态操作暂不可核对，有请求编号请保留原号重试'


def _account_store(account, role):
    store = current_store()
    if (store is None or not store.is_active or not isinstance(account, ClubAccount)
            or account._state.adding or account._state.db != store.database_alias
            or account.account_type != role):
        raise PermissionDenied('无法核验本店账号')
    return store


def _staff_records(account, *, target_id=None, lock=False):
    store = _account_store(account, ClubAccount.AccountType.STAFF)
    ids = {account.pk} if target_id is None else {account.pk, target_id}
    accounts = ClubAccount.objects.filter(pk__in=ids, account_type=ClubAccount.AccountType.STAFF).order_by('pk')
    members = AdminMembership.objects.filter(account_id__in=ids).order_by('account_id')
    if lock:
        accounts = accounts.select_for_update()
        members = members.select_for_update()
    accounts = {row.pk: row for row in accounts}
    members = {row.account_id: row for row in members}
    actor = accounts.get(account.pk)
    member = members.get(account.pk)
    if (not actor or actor.account_no != account.account_no or not actor.is_active or not actor.can_login
            or not member or not member.is_active):
        raise PermissionDenied('后台账号不可用')
    return store, accounts, members


def _require_first_admin(store, actor, member):
    if store.initialized_at is None or not member.roles.filter(code='super_admin', is_active=True).exists():
        raise PermissionDenied('仅建店登记的首位门店超管可以管理动态授权')
    try:
        registered = StoreProvisioningClaim.objects.filter(store_id=store.pk).values_list('admin_username', flat=True).first()
    except (DatabaseError, InterfaceError) as exc:
        raise ModerationUnavailable('首位门店超管暂不可核对，请稍后重试') from exc
    if actor.username != registered:
        raise PermissionDenied('仅建店登记的首位门店超管可以管理动态授权')


def _active_grant_for(grant_model, actor, member):
    return grant_model.objects.filter(
        account=actor, account_no=actor.account_no, membership_id=member.pk, is_active=True,
    ).first()


def _require_grant(actor, member):
    grant = _active_grant_for(ProviderFeedModerationGrant, actor, member)
    if grant is None:
        raise PermissionDenied('未获本店动态审核、发布和下架授权')
    return grant


def _grant_data(target, member, grant):
    return {
        'account_id': target.pk,
        'account_no': target.account_no,
        'version': grant.version if grant else 0,
        'is_active': bool(grant and grant.is_active and grant.account_no == target.account_no
                          and member and member.pk == grant.membership_id and member.is_active
                          and target.is_active and target.can_login),
    }


def read_grant(account, target_id, *, grant_model=ProviderFeedModerationGrant):
    store, accounts, members = _staff_records(account, target_id=target_id)
    _require_first_admin(store, accounts[account.pk], members[account.pk])
    target = accounts.get(target_id)
    if target is None:
        raise NotFound('本店员工不存在')
    grant = grant_model.objects.filter(account=target).first()
    return _grant_data(target, members.get(target_id), grant)


def _change_grant(kind, target, member, expected_version, *, grant_model=ProviderFeedModerationGrant):
    if target is None:
        raise NotFound('本店员工不存在')
    current = grant_model.objects.filter(account=target).first()
    before = _grant_data(target, member, current)
    if before['version'] != expected_version:
        raise ModerationConflict('动态授权版本已变化，请刷新后重试')
    if kind == Kind.GRANT:
        if not target.is_active or not target.can_login or not member or not member.is_active:
            raise PermissionDenied('只能授权当前可登录的本店员工')
        current, _ = grant_model.objects.update_or_create(account=target, defaults={
            'account_no': target.account_no, 'membership_id': member.pk, 'is_active': True,
            'version': expected_version + 1,
        })
    else:
        if current is None:
            raise NotFound('本店员工的动态授权不存在')
        current.is_active = False
        current.version += 1
        current.save(update_fields=['is_active', 'version'])
    return before, _grant_data(target, member, current)


def _latest_decision(review):
    return (ProviderFeedModerationAction.objects.select_related('compliance_receipt')
            .filter(review=review, kind__in=REVIEW_ACTIONS).order_by('-id').first())


def _proof(decision, review):
    if not decision or decision.kind != Kind.APPROVE or decision.review_id != review.pk:
        return None
    receipt = decision.compliance_receipt
    if (not receipt or receipt.content_type != CONTENT_TYPE or receipt.object_id != review.pk
            or receipt.field_name != PROVIDER_FEED_TEXT or receipt.actor_account_id != decision.actor_id
            or receipt.content_sha256 != hashlib.sha256(review.submitted_text.encode('utf-8')).hexdigest()
            or receipt.rule_version < 1 or len(receipt.rule_set_sha256) != 64
            or receipt.matched_rule_codes != [] or receipt.exempted_rule_codes != []):
        return None
    if not isinstance(decision.result, dict) or any(
        decision.result.get(key) != value for key, value in _proof_data(receipt).items()
    ):
        return None
    return receipt


def _proof_data(receipt):
    return {
        'compliance_receipt_id': receipt.pk, 'content_sha256': receipt.content_sha256,
        'rule_version': receipt.rule_version, 'rule_set_sha256': receipt.rule_set_sha256,
    }


def _matches_current_rules(receipt, check):
    return (receipt.content_sha256, receipt.rule_version, receipt.rule_set_sha256) == (
        check.content_sha256, check.version, check.digest,
    )


def _locked_review(review_id, expected_version):
    review = ProviderFeedReviewRequest.objects.filter(pk=review_id).first()
    if review is None:
        raise NotFound('本店审核申请不存在')
    # Private draft changes and bans both serialize on the author row.
    author = ClubAccount.objects.select_for_update().filter(
        pk=review.author_id, account_type=ClubAccount.AccountType.PROVIDER, is_active=True,
        can_login=True, can_view=True, license_membership_active=True,
    ).first()
    draft = ProviderFeedDraft.objects.select_for_update().filter(pk=review.draft_id).first()
    if (not author or not draft or draft.author_id != author.pk or draft.withdrawn_at is not None
            or draft.business_cycle != author.business_cycle):
        raise NotFound('审核申请已失效')
    if not (expected_version == review.draft_version == draft.version and review.submitted_text == draft.text):
        raise ModerationConflict('审核申请与当前草稿版本或原文不一致')
    return draft, review


def _review_data(review):
    return {'review_id': review.pk, 'draft_id': review.draft_id, 'draft_version': review.draft_version}


def _decide(operation, draft, review, latest, reason):
    before = {'decision_id': latest.pk if latest else None}
    if latest and latest.kind == Kind.REJECT:
        raise ModerationConflict('本次申请已经驳回，请重新提交审核')
    if (operation.kind == Kind.REJECT and draft.current_publication_id
            and ProviderFeedPublication.objects.filter(pk=draft.current_publication_id, approval__review=review).exists()):
        raise ModerationConflict('请先下架本次申请发布的版本')
    result = {**_review_data(review), 'decision_id': operation.pk, 'reason': reason, 'status': 'REJECTED'}
    if operation.kind == Kind.APPROVE:
        check = check_content(PROVIDER_FEED_TEXT, review.submitted_text, enabled=True, lock_rules=True)
        operation.compliance_receipt = record_content_receipt(
            CONTENT_TYPE, review.pk, PROVIDER_FEED_TEXT, check, actor_account=operation.actor,
        )
        result.update(status='APPROVED', **_proof_data(operation.compliance_receipt))
    return before, result


def _publish(draft, review, latest, approval_id):
    if not latest or latest.pk != approval_id:
        raise ModerationConflict('审核通过凭证已变化，请重新核对')
    receipt = _proof(latest, review)
    if not receipt:
        raise ModerationConflict('缺少可核验的原文审核凭证，请重新审核')
    check = check_content(PROVIDER_FEED_TEXT, review.submitted_text, enabled=True, lock_rules=True)
    if not _matches_current_rules(receipt, check):
        raise ModerationConflict('现行合规规则已变化，请重新审核')
    previous_id = draft.current_publication_id
    if (ProviderFeedPublication.objects.filter(approval=latest).exists()
            or previous_id and ProviderFeedPublication.objects.filter(
                pk=previous_id, approval__review__draft_version=draft.version).exists()):
        raise ModerationConflict('本版本或该审核凭证已有发布记录，请核对原发布')
    publication = ProviderFeedPublication.objects.create(approval=latest)
    draft.current_publication = publication
    draft.save(update_fields=['current_publication'])
    return {'publication_id': previous_id}, {
        **_review_data(review), 'publication_id': publication.pk, 'published_version': review.draft_version,
        'approval_id': latest.pk, 'published_at': publication.published_at.isoformat(),
        'status': 'PUBLISHED', **_proof_data(receipt),
    }


def _take_down(publication_id, published_version, reason):
    pub = (ProviderFeedPublication.objects.select_related('approval__review')
           .filter(pk=publication_id).first())
    if not pub:
        raise NotFound('本店发布版本不存在')
    review = pub.approval.review
    draft = ProviderFeedDraft.objects.select_for_update().get(pk=review.draft_id)
    if draft.current_publication_id != pub.pk or review.draft_version != published_version:
        raise ModerationConflict('当前发布或发布版本已变化')
    # An obsolete or unverifiable rule must never prevent removal.
    draft.current_publication = None
    draft.save(update_fields=['current_publication'])
    before = {'publication_id': pub.pk, 'status': 'PUBLISHED'}
    after = {**_review_data(review), 'publication_id': pub.pk, 'published_version': published_version,
             'approval_id': pub.approval_id, 'reason': reason, 'status': 'TAKEN_DOWN'}
    return before, after


def _record_audit(request, operation, *, store, target_id, grant, before, resource_prefix='provider-feed'):
    AdminAuditLog.objects.create(
        operator=getattr(request, 'legacy_user', None), operator_account=operation.actor,
        operator_name=actor_label_for_account(operation.actor), method=request.method,
        path=request.path[:255], resource=resource_prefix + '-' + operation.kind.lower().replace('_', '-'),
        object_id=str(target_id), status_code=200,
        request_body={'store': store.slug, 'client_request_id': operation.client_request_id,
                      'action_id': operation.pk, 'actor_account_no': operation.actor.account_no,
                      'grant_version': grant.version if grant else None,
                      'before': before, 'after': operation.result},
    )


@api_lock_conflict
def moderate(request, kind, target_id, values):
    is_delegation = kind in GRANT_ACTIONS
    # Keep the control-plane pointer locked until the tenant decision commits.
    rule_scope = directory_transaction.atomic(using='default') if kind in (Kind.APPROVE, Kind.PUBLISH) else nullcontext()
    with rule_scope, transaction.atomic():
        account = request.account
        store, accounts, members = _staff_records(account, target_id=target_id if is_delegation else None, lock=True)
        actor, member = accounts[account.pk], members[account.pk]
        grant = None
        if is_delegation:
            _require_first_admin(store, actor, member)
        else:
            grant = _require_grant(actor, member)
        request_id = values['client_request_id']
        fingerprint = hashlib.sha256(json.dumps([kind, target_id, values], sort_keys=True).encode()).hexdigest()
        original = ProviderFeedModerationAction.objects.filter(actor=actor, client_request_id=request_id).first()
        if original:
            if original.request_sha256 != fingerprint:
                raise ModerationConflict('原请求编号已用于其他操作')
            return original.result
        operation = ProviderFeedModerationAction.objects.create(
            actor=actor, kind=kind, client_request_id=request_id, request_sha256=fingerprint,
        )
        if is_delegation:
            before, result = _change_grant(kind, accounts.get(target_id), members.get(target_id), values['expected_version'])
        elif kind == Kind.TAKE_DOWN:
            before, result = _take_down(target_id, values['published_version'], values['reason'])
        else:
            draft, review = _locked_review(target_id, values['draft_version'])
            latest = _latest_decision(review)
            if kind in REVIEW_ACTIONS:
                before, result = _decide(operation, draft, review, latest, values.get('reason', ''))
            else:
                before, result = _publish(draft, review, latest, values['approval_id'])
        operation.result = result
        operation.review_id = result.get('review_id')
        operation.save(update_fields=['result', 'review', 'compliance_receipt'])
        _record_audit(request, operation, store=store, target_id=target_id, grant=grant, before=before)
        return result


def _current_reviews():
    return ProviderFeedReviewRequest.objects.select_related('draft').filter(
        draft__withdrawn_at__isnull=True, draft_version=F('draft__version'), author_id=F('draft__author_id'),
        author__account_type=ClubAccount.AccountType.PROVIDER, author__is_active=True,
        author__can_login=True, author__can_view=True, author__license_membership_active=True,
        author__business_cycle=F('draft__business_cycle'),
    )


def staff_reviews(account):
    _, accounts, members = _staff_records(account)
    _require_grant(accounts[account.pk], members[account.pk])
    return _current_reviews()


def _current_publications():
    return ProviderFeedPublication.objects.filter(approval__review__draft__current_publication_id=F('pk'))


def staff_publications(account):
    _, accounts, members = _staff_records(account)
    _require_grant(accounts[account.pk], members[account.pk])
    return _current_publications().select_related('approval__review', 'approval__compliance_receipt')


def publication_approval_data(publication, review):
    approval = publication.approval
    return approval.result if _proof(approval, review) else None


def review_outcome(review):
    current = (ProviderFeedPublication.objects.select_related('approval__compliance_receipt')
               .filter(pk=review.draft.current_publication_id, approval__review=review).first())
    if current and _proof(current.approval, review):
        return {'status': 'PUBLISHED', 'publication_id': current.pk, 'decision_id': current.approval_id}
    latest = _latest_decision(review)
    if latest and latest.kind == Kind.REJECT:
        return latest.result
    receipt = _proof(latest, review)
    if receipt:
        try:
            check = check_content(PROVIDER_FEED_TEXT, review.submitted_text, enabled=True)
        except (ComplianceUnavailable, ComplianceViolation):
            pass
        else:
            if _matches_current_rules(receipt, check):
                return latest.result
    return {'status': 'PENDING_REVIEW'}


def published_feed(account, *, lock_account=False):
    _account_store(account, ClubAccount.AccountType.BOSS)
    buyers = ClubAccount.objects.filter(
        pk=account.pk, account_type=ClubAccount.AccountType.BOSS, business_cycle=account.business_cycle,
        is_active=True, can_login=True, can_view=True, license_membership_active=True,
    )
    if not (buyers.select_for_update() if lock_account else buyers).exists():
        raise PermissionDenied('本店老板账号不可用')
    return current_visible_publications()


def current_visible_publications():
    return _current_publications().select_related(
        'approval__review__author', 'approval__compliance_receipt',
    ).filter(
        approval__kind=Kind.APPROVE, approval__compliance_receipt__isnull=False,
        approval__review__draft__withdrawn_at__isnull=True,
        approval__review__draft__author_id=F('approval__review__author_id'),
        approval__review__draft__business_cycle=F('approval__review__author__business_cycle'),
        approval__review__author__account_type=ClubAccount.AccountType.PROVIDER,
        approval__review__author__is_active=True, approval__review__author__can_login=True,
        approval__review__author__can_view=True, approval__review__author__license_membership_active=True,
    )


def publication_data(publication):
    review = publication.approval.review
    if not _proof(publication.approval, review):
        return None
    return {'id': publication.pk, 'text': review.submitted_text, 'published_version': review.draft_version,
            'published_at': publication.published_at.isoformat(),
            'author': {'id': review.author_id, 'nickname': review.author.nickname}}
