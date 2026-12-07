"""Review immutable evaluations and display approved text within its original publication."""
import hashlib
from contextlib import nullcontext

from django.db import transaction as directory_transaction
from django.db.models import F, Q
from rest_framework.exceptions import NotFound, PermissionDenied

from club_accounts.models import ClubAccount
from common.compliance import PROVIDER_FEED_EVALUATION_TEXT, check_content
from stores.db import transaction

from common.canonical_json import digest as compute_digest
from .db_conflict import api_lock_conflict
from .models import ProviderFeedEvaluation, ProviderFeedEvaluationAction, ProviderFeedEvaluationGrant
from .provider_feed_favorites import _lock_visible_publication
from .provider_feed_moderation import (
    ModerationConflict, _active_grant_for, _change_grant, _record_audit, _require_first_admin, _staff_records,
    current_visible_publications, publication_data, published_feed,
)


EvaluationKind = ProviderFeedEvaluationAction.Kind
_GRANTS = (EvaluationKind.GRANT, EvaluationKind.REVOKE)


def _require_evaluation_grant(account, member):
    grant = _active_grant_for(ProviderFeedEvaluationGrant, account, member)
    if grant is None:
        raise PermissionDenied('未获本店动态评价审核授权')
    return grant


def _current_evaluations():
    return ProviderFeedEvaluation.objects.filter(
        publication_id__in=current_visible_publications().values('pk'),
        buyer__account_type=ClubAccount.AccountType.BOSS,
        buyer__business_cycle=F('business_cycle'), buyer__is_active=True,
        buyer__can_login=True, buyer__can_view=True, buyer__license_membership_active=True,
    ).select_related('decision', 'publication__approval__review__author', 'publication__approval__compliance_receipt')


def visible_evaluations(account, publication_id):
    publication = published_feed(account).filter(pk=publication_id).first()
    if publication is None or publication_data(publication) is None:
        raise NotFound('本店动态不可见')
    return _current_evaluations().filter(publication=publication, decision__kind=EvaluationKind.APPROVE)


def staff_evaluations(account):
    _, accounts, members = _staff_records(account)
    _require_evaluation_grant(accounts[account.pk], members[account.pk])
    return _current_evaluations().filter(Q(decision__isnull=True) | Q(decision__kind=EvaluationKind.APPROVE))


def _version_data(evaluation, published_version):
    return {'evaluation_id': evaluation.pk, 'publication_id': evaluation.publication_id,
            'published_version': published_version}


def _has_approval(evaluation, published_version):
    decision = evaluation.decision
    if decision is None or decision.kind != EvaluationKind.APPROVE or decision.evaluation_id != evaluation.pk:
        return False
    result = decision.result
    if not isinstance(result, dict):
        return False
    expected = _version_data(evaluation, published_version)
    expected.update(status='APPROVED', approval_id=decision.pk,
                    content_sha256=hashlib.sha256(evaluation.content.encode('utf-8')).hexdigest())
    version = result.get('rule_version')
    digest = result.get('rule_set_sha256')
    return (all(result.get(key) == value for key, value in expected.items())
            and type(version) is int and version > 0 and isinstance(digest, str) and len(digest) == 64)


def evaluation_data(evaluation, *, staff=False):
    publication = publication_data(evaluation.publication)
    if publication is None:
        return None
    version = publication['published_version']
    approved = _has_approval(evaluation, version)
    if not approved and (not staff or evaluation.decision_id is not None):
        return None
    data = {'id': evaluation.pk, 'content': evaluation.content, 'submitted_at': evaluation.submitted_at.isoformat()}
    if staff:
        data.update(publication_id=evaluation.publication_id, published_version=version,
                    status='APPROVED' if approved else 'PENDING_REVIEW', approval_id=evaluation.decision_id)
    return data


def _lock_evaluation(evaluation_id, kind, published_version):
    source = (ProviderFeedEvaluation.objects.select_related('buyer', 'publication__approval__review')
              .filter(pk=evaluation_id).first())
    if source is None:
        raise NotFound('本店动态评价不存在')
    if source.publication.approval.review.draft_version != published_version:
        raise ModerationConflict('评价所属发布版本不一致')

    # Review shares the buyer, author and draft locks used at submission.
    # Removal can close a historical approval even while its parent is hidden.
    if kind != EvaluationKind.TAKE_DOWN:
        if source.business_cycle != source.buyer.business_cycle:
            raise NotFound('动态评价所属账号周期已失效')
        try:
            _lock_visible_publication(source.buyer, source.publication_id)
        except PermissionDenied as exc:
            raise NotFound('动态评价所属账号不可用') from exc
    return ProviderFeedEvaluation.objects.select_for_update().get(pk=source.pk)


def _decide(operation, evaluation, values):
    kind = operation.kind
    version = values['published_version']
    result = _version_data(evaluation, version)
    result['decision_id'] = operation.pk
    if kind == EvaluationKind.TAKE_DOWN:
        current = evaluation.decision
        if current is None or current.kind != EvaluationKind.APPROVE or current.evaluation_id != evaluation.pk:
            raise ModerationConflict('仅可下架已通过的本店动态评价')
        if current.pk != values['approval_id']:
            raise ModerationConflict('评价审核凭证已变化，请重新核对')
        before = {'status': 'APPROVED', 'approval_id': current.pk}
        result.update(status='TAKEN_DOWN', approval_id=current.pk, reason=values['reason'])
    else:
        if evaluation.decision_id is not None:
            raise ModerationConflict('该评价已有审核结果，请核对原操作')
        before = {'status': 'PENDING_REVIEW'}
        if kind == EvaluationKind.APPROVE:
            check = check_content(PROVIDER_FEED_EVALUATION_TEXT, evaluation.content, enabled=True, lock_rules=True)
            result.update(status='APPROVED', approval_id=operation.pk, content_sha256=check.content_sha256,
                          rule_version=check.version, rule_set_sha256=check.digest)
        else:
            result.update(status='REJECTED', reason=values['reason'])
    evaluation.decision = operation
    evaluation.save(update_fields=['decision'])
    return before, result


@api_lock_conflict
def moderate_evaluation(request, kind, target_id, values):
    delegation = kind in _GRANTS
    rule_scope = directory_transaction.atomic(using='default') if kind == EvaluationKind.APPROVE else nullcontext()
    with rule_scope, transaction.atomic():
        account = request.account
        store, accounts, members = _staff_records(account, target_id=target_id if delegation else None, lock=True)
        actor, membership = accounts[account.pk], members[account.pk]
        grant = None
        if delegation:
            _require_first_admin(store, actor, membership)
        else:
            grant = _require_evaluation_grant(actor, membership)
        request_id = values['client_request_id']
        fingerprint = compute_digest([kind, target_id, values], compact=False)
        original = ProviderFeedEvaluationAction.objects.filter(actor=actor, client_request_id=request_id).first()
        if original is not None:
            if original.client_request_id != request_id or original.request_sha256 != fingerprint:
                raise ModerationConflict('原请求编号已用于其他评价操作')
            return original.result

        operation = ProviderFeedEvaluationAction.objects.create(
            actor=actor, kind=kind, client_request_id=request_id, request_sha256=fingerprint,
        )
        if delegation:
            before, result = _change_grant(
                kind, accounts.get(target_id), members.get(target_id), values['expected_version'],
                grant_model=ProviderFeedEvaluationGrant,
            )
        else:
            evaluation = _lock_evaluation(target_id, kind, values['published_version'])
            operation.evaluation = evaluation
            before, result = _decide(operation, evaluation, values)
        operation.result = result
        operation.save(update_fields=['result', 'evaluation'])
        _record_audit(request, operation, store=store, target_id=target_id, grant=grant, before=before,
                      resource_prefix='provider-feed-evaluation')
        return result
