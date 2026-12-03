"""Pay for a gift from one provider publication and recover the original receipt."""
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from orders.gift_receipts import original_gift_receipt, valid_gift_request_id
from orders.views import TipOrderView
from wallet.receipts import recover_fund_result

from .db_conflict import api_lock_conflict
from .provider_feed_moderation import published_feed


GIFT_SCOPE = 'order.feed_gift'
GIFT_FIELDS = {
    'client_request_id', 'published_version', 'gift_service_id', 'quantity',
    'expected_amount', 'coin_units_per_coin', 'naming_title',
}


@method_decorator(never_cache, name='dispatch')
class ProviderFeedGiftView(TipOrderView):
    parser_classes = [JSONParser]
    receipt_scope = GIFT_SCOPE

    def post(self, request, publication_id):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            raise PermissionDenied('仅本店老板可以赠送礼物')
        if not isinstance(request.data, dict) or not valid_gift_request_id(request.data.get('client_request_id')):
            return Response({'code': 400, 'msg': '请提供有效的原请求编号'}, status=400)
        return self._send(request, publication_id)

    @api_lock_conflict
    @recover_fund_result(GIFT_SCOPE)
    def _send(self, request, publication_id):
        version = request.data.get('published_version')
        gift_id = request.data.get('gift_service_id')
        if (request.data.keys() - GIFT_FIELDS or type(version) is not int or not 0 < version < 2 ** 63
                or type(gift_id) is not int or not 0 < gift_id < 2 ** 63):
            return Response({'code': 400, 'msg': '请提供发布版本和一款礼物'}, status=400)
        try:
            if not 0 < publication_id < 2 ** 63:
                raise NotFound('本店动态不可见')
            publication = published_feed(request.account).filter(pk=publication_id).first()
            if publication is None:
                raise NotFound('本店动态不可见')
            return self.send_gift(request, feed_publication=publication)
        except (NotFound, PermissionDenied) as exc:
            # Return through the funds recovery wrapper if a competing payment
            # committed while this request was waiting to recheck visibility.
            return Response({'code': exc.status_code, 'msg': str(exc.detail)}, status=exc.status_code)


@method_decorator(never_cache, name='dispatch')
class ProviderFeedGiftReceiptView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]
    throttle_scope = 'order_write'

    def post(self, request, publication_id):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            raise PermissionDenied('仅赠送老板可以核对')
        if not isinstance(request.data, dict) or request.data.keys() != {'client_request_id', 'payload'}:
            return Response({'code': 400, 'msg': '请提供原赠送凭证'}, status=400)
        request_id, payload = request.data['client_request_id'], request.data['payload']
        if not valid_gift_request_id(request_id) or not isinstance(payload, dict) or 'client_request_id' in payload:
            return Response({'code': 400, 'msg': '请提供原赠送凭证'}, status=400)
        return original_gift_receipt(
            request.account, request_id, path=request.path.removesuffix('receipt/'), payload=payload, scope=GIFT_SCOPE,
        )
