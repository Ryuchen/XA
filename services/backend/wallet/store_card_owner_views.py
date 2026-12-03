from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.permissions import IsClubAccountAuthenticated
from wallet.models import BossCard
from wallet.money import COIN_HUNDREDTHS
from wallet.store_card_owner_read import list_owned_store_cards, read_owned_store_card


def _card_data(card):
    terms = card['opening_terms']
    return {
        'card_id': card['card_id'],
        'status': card['status'],
        'balance': card['principal_hundredths'],
        'coin_units_per_coin': COIN_HUNDREDTHS,
        'opening_terms': {
            'tier_id': terms['tier_id'],
            'tier_version': terms['tier_version'],
            'price_rate': terms['price_rate'],
            'eligible_service_ids': terms['eligible_service_ids'],
        },
        'consumed_amount': card['consumed_hundredths'],
        'refunded_amount': card['refunded_hundredths'],
        'received_fen': None,
        'payment_verification_status': 'UNVERIFIED',
    }


class StoreCardOwnerView(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, card_id=None):
        if card_id is None:
            data = [_card_data(card) for card in list_owned_store_cards(request.auth)]
        else:
            try:
                card = read_owned_store_card(request.auth, card_id)
            except BossCard.DoesNotExist as exc:
                raise NotFound('店存卡不存在') from exc
            data = _card_data(card)
            data['payments'] = [
                {'kind': receipt['kind'], 'received_fen': receipt['received_fen']}
                for receipt in card['receipts']
            ]
            amounts = [payment['received_fen'] for payment in data['payments']]
            if amounts and None not in amounts:
                data.update(received_fen=sum(amounts), payment_verification_status='VERIFIED')
        return Response({'code': 0, 'data': data}, headers={'Cache-Control': 'no-store'})
