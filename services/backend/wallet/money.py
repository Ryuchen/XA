"""Unit conversions shared by wallet accounting and offline cash evidence."""

# 1 yuan = 10 coins = 100 fen. The old ledger stored 10 units per coin.
COIN_HUNDREDTHS_PER_FEN = 10
COIN_HUNDREDTHS_PER_LEGACY_UNIT = 10


def legacy_coin_units_to_hundredths(units):
    return units * COIN_HUNDREDTHS_PER_LEGACY_UNIT


def split_coin_hundredths_at_fen(hundredths):
    """Return whole payable RMB fen and the unpayable coin hundredths."""
    if type(hundredths) is not int or hundredths < 0:
        raise ValueError('待兑换店币须为非负整数百分位')
    return divmod(hundredths, COIN_HUNDREDTHS_PER_FEN)


def legacy_coin_units_to_fen(units):
    fen, _remainder = split_coin_hundredths_at_fen(legacy_coin_units_to_hundredths(units))
    return fen
