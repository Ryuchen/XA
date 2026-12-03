"""Pure store-card terms (PC01, PC02a).

Callers validate ownership, card state, authoritative catalog, and funding
before a write. These helpers do not authorize actions or post payments.
"""
from dataclasses import dataclass

from wallet.money import COIN_HUNDREDTHS_PER_FEN, COIN_HUNDREDTHS, coin_amount_limit


@dataclass(frozen=True)
class StoreCardOpeningTerms:
    store_slug: str
    tier_id: int
    tier_version: int
    price_rate: int
    eligible_service_ids: frozenset[int]

    def __post_init__(self):
        if not isinstance(self.store_slug, str) or not self.store_slug.strip():
            raise ValueError('店存卡门店无效')
        if any(type(value) is not int or value <= 0 for value in (self.tier_id, self.tier_version)):
            raise ValueError('店存卡档位或版本无效')
        if type(self.price_rate) is not int or not 0 <= self.price_rate <= 100:
            raise ValueError('店存卡折扣比例无效')
        service_ids = frozenset(self.eligible_service_ids)
        if any(type(value) is not int or value <= 0 for value in service_ids):
            raise ValueError('店存卡适用商品无效')
        object.__setattr__(self, 'eligible_service_ids', service_ids)

    def rate_for_service(self, *, store_slug, service_id, is_companion_service):
        """Return opening price rate for listed own-store services, otherwise None.

        The caller derives the service kind and ID from the trusted catalog;
        gifts, tips and items never qualify, even if they share a listed ID.
        """
        if (store_slug == self.store_slug and is_companion_service is True
                and type(service_id) is int and service_id in self.eligible_service_ids):
            return self.price_rate
        return None


def renewed_store_card_principal(*, card_tier_id, current_tier_id, principal_hundredths,
                                 paid_fen, minimum_fen, ceiling_fen):
    """Return post-renewal restricted principal in coin hundredths."""
    if any(type(value) is not int or value <= 0 for value in (card_tier_id, current_tier_id)):
        raise ValueError('店存卡档位无效')
    if card_tier_id != current_tier_id:
        raise ValueError('只能按原卡档续充')
    if type(principal_hundredths) is not int or not 0 <= principal_hundredths <= coin_amount_limit(COIN_HUNDREDTHS):
        raise ValueError('店存卡本金金额无效')
    if any(type(value) is not int or value <= 0 for value in (paid_fen, minimum_fen, ceiling_fen)):
        raise ValueError('续充金额或档位限额无效')
    if minimum_fen > ceiling_fen or ceiling_fen * COIN_HUNDREDTHS_PER_FEN > coin_amount_limit(COIN_HUNDREDTHS):
        raise ValueError('续充档位限额无效')
    if paid_fen < minimum_fen:
        raise ValueError('未达到当前卡档最低续充金额')
    renewed = principal_hundredths + paid_fen * COIN_HUNDREDTHS_PER_FEN
    if renewed > ceiling_fen * COIN_HUNDREDTHS_PER_FEN:
        raise ValueError('超出当前卡档本金上限')
    return renewed
