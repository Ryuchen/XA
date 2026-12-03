from django.db import DatabaseError, InterfaceError
from django.urls import path
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.permissions import IsClubAccountAuthenticated
from wallet.services import DERIVED_KEY_PREFIX

from .db_conflict import api_lock_conflict
from .provider_feed import _validated_text, get_draft, get_draft_review, request_draft_review, submit_draft, withdraw_draft
from .models import ProviderFeedEvaluation, ProviderFeedEvaluationGrant, ProviderFeedPublication
from .provider_feed_evaluations import submit_evaluation
from .provider_feed_evaluation_review import (
    EvaluationKind, evaluation_data, moderate_evaluation, staff_evaluations, visible_evaluations,
)
from .provider_feed_favorites import set_favorite, visible_favorites
from .provider_feed_moderation import (
    GRANT_ACTIONS, Kind, ModerationUnavailable, moderate, publication_approval_data, publication_data,
    published_feed, read_grant, review_outcome, staff_publications, staff_reviews,
)
from .views import IsBoss


@method_decorator(never_cache, name='dispatch')
class ProviderFeedDraftCreateView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    @api_lock_conflict
    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or set(data) != {'text', 'client_request_id'}:
            raise ValidationError('请提交草稿文字和请求编号')
        draft_id = submit_draft(request.account, **data)
        return Response({'code': 0, 'data': {'id': draft_id}})


@method_decorator(never_cache, name='dispatch')
class ProviderFeedDraftDetailView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, draft_id):
        draft = get_draft(request.account, draft_id)
        return Response({'code': 0, 'data': {
            'id': draft.pk, 'text': draft.text, 'submitted_at': draft.submitted_at.isoformat(),
            'version': draft.version,
        }})

    @api_lock_conflict
    def delete(self, request, draft_id):
        withdrawn_at = withdraw_draft(request.account, draft_id)
        return Response({'code': 0, 'data': {'id': draft_id, 'withdrawn_at': withdrawn_at.isoformat()}})


def _review_receipt(review, *, include_outcome=False):
    data = {
        'id': review.pk,
        'draft_id': review.draft_id,
        'draft_version': review.draft_version,
        'status': 'PENDING_REVIEW',
        'submitted_at': review.submitted_at.isoformat(),
    }
    if include_outcome:
        outcome = review_outcome(review)
        if outcome['status'] != 'PENDING_REVIEW':
            data['moderation'] = outcome
    return Response({'code': 0, 'data': data})


@method_decorator(never_cache, name='dispatch')
class ProviderFeedReviewRequestCreateView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    @api_lock_conflict
    def post(self, request, draft_id):
        data = request.data
        if not isinstance(data, dict) or set(data) != {'draft_version', 'client_request_id'}:
            raise ValidationError('请提交草稿版本和请求编号')
        return _review_receipt(request_draft_review(request.account, draft_id, **data))


@method_decorator(never_cache, name='dispatch')
class ProviderFeedReviewRequestDetailView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, draft_id, review_id):
        return _review_receipt(get_draft_review(request.account, draft_id, review_id), include_outcome=True)


_ACTION_FIELDS = {
    Kind.GRANT: {'expected_version'},
    Kind.REVOKE: {'expected_version'},
    Kind.APPROVE: {'draft_version'},
    Kind.REJECT: {'draft_version', 'reason'},
    Kind.PUBLISH: {'draft_version', 'approval_id'},
    Kind.TAKE_DOWN: {'published_version', 'reason'},
}
_EVALUATION_GRANTS = (EvaluationKind.GRANT, EvaluationKind.REVOKE)
_EVALUATION_ACTION_FIELDS = {
    EvaluationKind.GRANT: _ACTION_FIELDS[Kind.GRANT],
    EvaluationKind.REVOKE: _ACTION_FIELDS[Kind.REVOKE],
    EvaluationKind.APPROVE: {'published_version'},
    EvaluationKind.REJECT: {'published_version', 'reason'},
    EvaluationKind.TAKE_DOWN: {'published_version', 'approval_id', 'reason'},
}
_PAGE_SIZE = 50


def _moderation_body(body, fields):
    if not isinstance(body, dict) or set(body) != fields | {'client_request_id'}:
        raise ValidationError('请提交本次动态操作的请求编号及指定字段')
    cleaned = {'client_request_id': _validated_text(body['client_request_id'], field='client_request_id', max_length=64)}
    for field in fields:
        value = body[field]
        if field == 'reason':
            cleaned[field] = _validated_text(value, field=field, max_length=300)
        else:
            minimum = 0 if field == 'expected_version' else 1
            if type(value) is not int or not minimum <= value < 2**63:
                raise ValidationError({field: '编号或版本无效'})
            cleaned[field] = value
    return cleaned


def _page(request, rows, serialize):
    before_id = request.query_params.get('before_id')
    if before_id is not None:
        if (len(before_id) > 19 or not before_id.isascii() or not before_id.isdigit()
                or not 1 <= int(before_id) < 2**63):
            raise ValidationError({'before_id': '分页编号无效'})
        rows = rows.filter(pk__lt=int(before_id))
    rows = list(rows.order_by('-pk')[:_PAGE_SIZE + 1])
    return Response({'code': 0, 'data': {
        'list': [data for row in rows[:_PAGE_SIZE] if (data := serialize(row)) is not None],
        'next_before_id': rows[_PAGE_SIZE - 1].pk if len(rows) > _PAGE_SIZE else None,
    }})


def _staff_review_data(review):
    if review.submitted_text != review.draft.text:
        return None
    return {'id': review.pk, 'author_id': review.author_id, 'text': review.submitted_text,
            'draft_id': review.draft_id, 'draft_version': review.draft_version,
            'submitted_at': review.submitted_at.isoformat()}


@method_decorator(never_cache, name='dispatch')
class ProviderFeedModerationView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    action_fields = _ACTION_FIELDS
    perform = staticmethod(moderate)

    def post(self, request, target_id, kind):
        try:
            data = self.perform(request, kind, target_id, _moderation_body(request.data, self.action_fields[kind]))
        except (DatabaseError, InterfaceError) as exc:
            raise ModerationUnavailable() from exc
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': data})


@method_decorator(never_cache, name='dispatch')
class ProviderFeedModerationGrantView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, target_id):
        return Response({'code': 0, 'data': read_grant(request.account, target_id)})


@method_decorator(never_cache, name='dispatch')
class ProviderFeedModerationReviewView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, review_id=None):
        rows = staff_reviews(request.account)
        if review_id is None:
            return _page(request, rows, _staff_review_data)
        review = rows.filter(pk=review_id).first()
        data = _staff_review_data(review) if review else None
        if data is None:
            raise NotFound('本店审核申请不存在或已失效')
        data['moderation'] = review_outcome(review)
        publication = (ProviderFeedPublication.objects.filter(approval__review=review)
                       .select_related('approval__compliance_receipt').order_by('-pk').first())
        data['publication'] = None
        if publication is not None:
            data['publication'] = {
                'id': publication.pk,
                'approval_id': publication.approval_id,
                'status': 'PUBLISHED' if publication.pk == review.draft.current_publication_id else 'TAKEN_DOWN',
                'approval': publication_approval_data(publication, review),
            }
        return Response({'code': 0, 'data': data})


@method_decorator(never_cache, name='dispatch')
class ProviderFeedModerationPublicationsView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        return _page(request, staff_publications(request.account), self.serialize)

    @staticmethod
    def serialize(publication):
        review = publication.approval.review
        return {'id': publication.pk, 'review_id': review.pk, 'published_version': review.draft_version,
                'published_at': publication.published_at.isoformat(),
                'approval': publication_approval_data(publication, review)}


@method_decorator(never_cache, name='dispatch')
class ProviderFeedPublicationView(APIView):
    permission_classes = [IsBoss]

    def get(self, request, publication_id=None):
        rows = published_feed(request.account)
        if publication_id is None:
            return _page(request, rows, publication_data)
        publication = rows.filter(pk=publication_id).first()
        data = publication_data(publication) if publication else None
        if data is None:
            raise NotFound('本店动态不可见')
        return Response({'code': 0, 'data': data})


@method_decorator(never_cache, name='dispatch')
class ProviderFeedFavoritesView(APIView):
    permission_classes = [IsBoss]

    def get(self, request):
        return _page(request, visible_favorites(request.account), lambda row: publication_data(row.publication))


@method_decorator(never_cache, name='dispatch')
class ProviderFeedFavoriteView(APIView):
    permission_classes = [IsBoss]
    parser_classes = [JSONParser]

    def put(self, request, publication_id):
        body = request.data
        if not isinstance(body, dict) or set(body) != {'favorited', 'client_request_id'} or type(body['favorited']) is not bool:
            raise ValidationError('请提交收藏状态和请求编号')
        request_id = _validated_text(body['client_request_id'], field='client_request_id', max_length=64)
        if request_id.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')
        data = set_favorite(request.account, publication_id, favorited=body['favorited'], client_request_id=request_id)
        return Response({'code': 0, 'data': data})


@method_decorator(never_cache, name='dispatch')
class ProviderFeedEvaluationView(APIView):
    permission_classes = [IsBoss]
    parser_classes = [JSONParser]

    def get(self, request, publication_id):
        return _page(request, visible_evaluations(request.account, publication_id), evaluation_data)

    def post(self, request, publication_id):
        body = request.data
        if not isinstance(body, dict) or set(body) != {'order_id', 'content', 'client_request_id'}:
            raise ValidationError('请提交服务订单、评价内容和请求编号')
        order_id = body['order_id']
        if type(order_id) is not int or not 1 <= order_id < 2**63:
            raise ValidationError({'order_id': '服务订单编号无效'})
        content = _validated_text(body['content'], field='content', max_length=ProviderFeedEvaluation.MAX_CONTENT_LENGTH)
        request_id = _validated_text(
            body['client_request_id'], field='client_request_id',
            max_length=ProviderFeedEvaluation.MAX_REQUEST_ID_LENGTH,
        )
        evaluation = submit_evaluation(
            request.account, publication_id, order_id=order_id, content=content, client_request_id=request_id,
        )
        return Response({'code': 0, 'data': {
            'id': evaluation.pk,
            'publication_id': evaluation.publication_id,
            'published_version': evaluation.publication.approval.review.draft_version,
            'order_id': evaluation.service_order_id,
            'content': evaluation.content,
            'status': 'PENDING_REVIEW',
            'rule_version': evaluation.rule_version,
            'submitted_at': evaluation.submitted_at.isoformat(),
        }})


class ProviderFeedEvaluationGrantView(ProviderFeedModerationGrantView):
    def get(self, request, target_id):
        data = read_grant(request.account, target_id, grant_model=ProviderFeedEvaluationGrant)
        return Response({'code': 0, 'data': data})


class ProviderFeedEvaluationModerationView(ProviderFeedModerationView):
    action_fields = _EVALUATION_ACTION_FIELDS
    perform = staticmethod(moderate_evaluation)


@method_decorator(never_cache, name='dispatch')
class ProviderFeedStaffEvaluationView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, evaluation_id=None):
        rows = staff_evaluations(request.account)
        if evaluation_id is None:
            return _page(request, rows, lambda row: evaluation_data(row, staff=True))
        evaluation = rows.filter(pk=evaluation_id).first()
        data = evaluation_data(evaluation, staff=True) if evaluation is not None else None
        if data is None:
            raise NotFound('本店动态评价不可见')
        return Response({'code': 0, 'data': data})


admin_provider_feed_patterns = [
    path('grants/<int:target_id>/', ProviderFeedModerationGrantView.as_view()),
    path('review-requests/', ProviderFeedModerationReviewView.as_view()),
    path('review-requests/<int:review_id>/', ProviderFeedModerationReviewView.as_view()),
    path('publications/', ProviderFeedModerationPublicationsView.as_view()),
    *[
        path(f'grants/<int:target_id>/{kind.value.lower()}/', ProviderFeedModerationView.as_view(), {'kind': kind})
        for kind in GRANT_ACTIONS
    ],
    *[
        path(f'review-requests/<int:target_id>/{kind.value.lower()}/', ProviderFeedModerationView.as_view(), {'kind': kind})
        for kind in (Kind.APPROVE, Kind.REJECT, Kind.PUBLISH)
    ],
    path('publications/<int:target_id>/withdraw/', ProviderFeedModerationView.as_view(), {'kind': Kind.TAKE_DOWN}),
    path('evaluation-grants/<int:target_id>/', ProviderFeedEvaluationGrantView.as_view()),
    *[
        path(f'evaluation-grants/<int:target_id>/{kind.value.lower()}/',
             ProviderFeedEvaluationModerationView.as_view(), {'kind': kind})
        for kind in _EVALUATION_GRANTS
    ],
    path('evaluations/', ProviderFeedStaffEvaluationView.as_view()),
    path('evaluations/<int:evaluation_id>/', ProviderFeedStaffEvaluationView.as_view()),
    *[
        path(f'evaluations/<int:target_id>/{kind.value.lower()}/',
             ProviderFeedEvaluationModerationView.as_view(), {'kind': kind})
        for kind in (EvaluationKind.APPROVE, EvaluationKind.REJECT)
    ],
    path('evaluations/<int:target_id>/withdraw/', ProviderFeedEvaluationModerationView.as_view(),
         {'kind': EvaluationKind.TAKE_DOWN}),
]
