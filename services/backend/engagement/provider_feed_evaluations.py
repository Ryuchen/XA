"""Accept a private, version-bound evaluation from a buyer who received the service."""
from django.db import transaction as directory_transaction
from django.db.models import F
from rest_framework.exceptions import APIException, NotFound

from club_accounts.models import ClubAccount
from common.compliance import PROVIDER_FEED_EVALUATION_TEXT, ComplianceFieldNotCovered, check_content
from orders.models import Order, OrderParticipationSegment, OrderStatusLog
from stores.db import transaction

from .db_conflict import api_lock_conflict
from .models import ProviderFeedEvaluation
from .provider_feed_favorites import _lock_visible_publication
from .provider_feed_moderation import _account_store


class EvaluationRequestConflict(APIException):
    status_code = 409
    default_code = 'PROVIDER_FEED_EVALUATION_CONFLICT'
    default_detail = '请求编号已用于其他评价或账号周期'


def _author_served(order, review):
    author_id = review.author_id
    cycle = review.draft.business_cycle
    if not order.providers.filter(
        provider_account_id=author_id, provider_business_cycle=cycle, released_at__isnull=True,
    ).exists():
        return False

    segments = OrderParticipationSegment.objects.filter(attribution__order=order)
    if segments.exists():
        return segments.filter(provider_account_id=author_id, provider_business_cycle=cycle,
                               released_at__isnull=True, started_at__lte=order.completed_at).exists()

    stints = order.work_stints.all()
    if stints.exists():
        return stints.filter(account_id=author_id, released_at__isnull=True, started_at__lte=order.completed_at).exists()

    # With a transfer during service, a final assignment alone cannot prove entry.
    return not order.status_logs.filter(
        action=OrderStatusLog.Action.TRANSFER, created_at__gte=order.in_service_at,
    ).exists()


@api_lock_conflict
def submit_evaluation(account, publication_id, *, order_id, content, client_request_id):
    _account_store(account, ClubAccount.AccountType.BOSS)
    order_unavailable = '找不到本人和本店陪玩之间已完成的服务订单'
    with directory_transaction.atomic(using='default'), transaction.atomic():
        order = Order.objects.select_for_update().filter(
            pk=order_id, customer_account_id=account.pk, business_cycle=account.business_cycle,
            status=Order.Status.COMPLETED, is_gift_snapshot=False, completed_at__gte=F('in_service_at'),
        ).first()
        if order is None or not order.status_logs.filter(
            action=OrderStatusLog.Action.COMPLETE, from_status=Order.Status.IN_SERVICE, to_status=Order.Status.COMPLETED,
        ).exists():
            raise NotFound(order_unavailable)

        publication = _lock_visible_publication(account, publication_id)
        review = publication.approval.review
        if not _author_served(order, review):
            raise NotFound(order_unavailable)

        saved = (ProviderFeedEvaluation.objects.select_related('publication__approval__review')
                 .filter(buyer=account, client_request_id=client_request_id).first())
        if saved is not None:
            if (saved.business_cycle != account.business_cycle or saved.publication_id != publication.pk
                    or saved.service_order_id != order.pk or saved.content != content
                    or saved.client_request_id != client_request_id):
                raise EvaluationRequestConflict()
            return saved

        try:
            check = check_content(PROVIDER_FEED_EVALUATION_TEXT, content, enabled=True, lock_rules=True)
        except ComplianceFieldNotCovered:
            # The private receipt remains pending until a published rule explicitly covers this field.
            check = None
        return ProviderFeedEvaluation.objects.create(
            buyer=account, business_cycle=account.business_cycle, publication=publication,
            service_order_id=order.pk, client_request_id=client_request_id, content=content,
            rule_version=check.version if check else None,
            rule_set_sha256=check.digest if check else '',
            content_sha256=check.content_sha256 if check else '',
        )
