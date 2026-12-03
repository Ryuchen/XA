"""Bookmarks for visible provider publications and the buyer's current cycle."""
from rest_framework.exceptions import APIException, NotFound

from club_accounts.models import ClubAccount
from stores.db import transaction
from wallet.models import IdempotencyKey
from wallet.services import claim_idempotency_key

from .db_conflict import api_lock_conflict
from .models import ProviderFeedDraft, ProviderFeedFavorite
from .provider_feed_moderation import publication_data, published_feed


FAVORITE_SCOPE = 'club.provider-feed-favorite'


class FavoriteRequestConflict(APIException):
    status_code = 409
    default_code = 'PROVIDER_FEED_FAVORITE_CONFLICT'
    default_detail = '请求编号已用于其他操作或账号周期'


def _buyer_favorites(account):
    return ProviderFeedFavorite.objects.filter(account=account, business_cycle=account.business_cycle)


def visible_favorites(account):
    publications = published_feed(account)
    return _buyer_favorites(account).filter(publication_id__in=publications.values('pk')).select_related(
        'publication__approval__review__author', 'publication__approval__compliance_receipt',
    )


def _lock_visible_publication(account, publication_id):
    visible = published_feed(account, lock_account=True).filter(pk=publication_id)
    source = visible.values_list('approval__review__author_id', 'approval__review__draft_id').first()
    if source is not None:
        author_id, draft_id = source
        # Match the author lock for ban/withdrawal and the draft lock for publishing/removal.
        ClubAccount.objects.select_for_update().filter(pk=author_id).exists()
        ProviderFeedDraft.objects.select_for_update().filter(pk=draft_id).exists()
        publication = visible.first()
        if publication is not None and publication_data(publication) is not None:
            return publication
    raise NotFound('本店动态不可见')


@api_lock_conflict
@transaction.atomic
def set_favorite(account, publication_id, *, favorited, client_request_id):
    publication = _lock_visible_publication(account, publication_id)
    fingerprint = f'{account.business_cycle}:{publication.pk}:{int(favorited)}'
    request_key = {'account': account, 'request_id': client_request_id}
    data = {'publication_id': publication.pk, 'favorited': favorited}
    receipt = IdempotencyKey.objects.filter(**request_key).first()
    if receipt is not None:
        saved = receipt.response
        if (receipt.scope != FAVORITE_SCOPE or receipt.request_fingerprint != fingerprint
                or not isinstance(saved, dict) or saved.get('publication_id') != publication.pk
                or saved.get('favorited') is not favorited):
            raise FavoriteRequestConflict()
        return saved
    if not claim_idempotency_key(**request_key, scope=FAVORITE_SCOPE):
        raise FavoriteRequestConflict()
    if favorited:
        ProviderFeedFavorite.objects.get_or_create(
            account=account, business_cycle=account.business_cycle, publication=publication,
        )
    else:
        _buyer_favorites(account).filter(publication=publication).delete()
    IdempotencyKey.objects.filter(**request_key, scope=FAVORITE_SCOPE).update(
        request_fingerprint=fingerprint, response=data,
    )
    return data
