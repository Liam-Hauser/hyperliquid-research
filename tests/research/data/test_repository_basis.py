"""DB-free: no engine, no connection, no database of any kind."""
from unittest.mock import MagicMock

from research.data import repository
from research.data.schema import Asset


class FakeSession:
    """Just enough Session for ensure_asset / backfill: nothing is ever executed against a database."""
    def __init__(self, existing_id=None, rowcount=0):
        self.added, self.executed, self._existing, self._rowcount = [], [], existing_id, rowcount

    def execute(self, stmt):
        self.executed.append(stmt)
        result = MagicMock()
        result.scalar_one_or_none.return_value = self._existing
        result.rowcount = self._rowcount
        return result

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        for o in self.added:
            if isinstance(o, Asset):
                o.id = 99


def client_returning(universe_asset):
    c = MagicMock()
    c.get_universe_asset.return_value = universe_asset
    c.get_perp_dex_index.return_value = 8
    c.get_index_in_meta.return_value = 63
    return c


def test_ensure_asset_marks_a_delisted_market_delisted():
    s = FakeSession()
    repository.ensure_asset(s, client_returning({"name": "km:US500", "szDecimals": 2, "isDelisted": True}), "km", "US500")
    [asset] = s.added
    assert asset.is_delisted is True


def test_ensure_asset_treats_an_absent_isdelisted_key_as_live():
    s = FakeSession()
    repository.ensure_asset(s, client_returning({"name": "xyz:SP500", "szDecimals": 3}), "xyz", "SP500")
    [asset] = s.added
    assert asset.is_delisted is False
    assert asset.asset_index == 100_000 + 8 * 10_000 + 63      # existing formula untouched


def test_ensure_asset_returns_the_existing_row_without_writing():
    s = FakeSession(existing_id=5)
    assert repository.ensure_asset(s, client_returning(None), "xyz", "SP500") == 5
    assert s.added == []


def test_aligned_pair_series_returns_only_bars_both_coins_have_in_the_half_open_range():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from research.data.schema import Candle

    engine = create_engine("sqlite://")        # a throwaway in-memory, in-process engine: not a database server
    Candle.__table__.create(engine)

    def c(i, coin, t, close, vol, interval="1h"):
        return Candle(id=i, coin_id=coin, server_time=t, interval=interval, open=close, high=close,
                      low=close, close=close, volume=vol)

    H = 3_600_000
    with Session(engine) as s:
        s.add_all([c(1, 3, 0, 10.0, 1.0), c(2, 3, H, 11.0, 2.0), c(3, 3, 2 * H, 12.0, 3.0),
                   c(4, 4, H, 21.0, 4.0), c(5, 4, 2 * H, 22.0, 5.0), c(6, 4, 3 * H, 23.0, 6.0),
                   c(7, 3, H, 99.0, 9.0, interval="4h"), c(8, 4, H, 98.0, 8.0, interval="4h")])
        s.commit()
        both = [(H, 11.0, 21.0, 2.0, 4.0), (2 * H, 12.0, 22.0, 3.0, 5.0)]
        assert repository.aligned_pair_series(s, 3, 4, 0, 3 * H) == both
        assert repository.aligned_pair_series(s, 3, 4, 0, 2 * H) == both[:1]          # end is exclusive
        assert repository.aligned_pair_series(s, 4, 3, 0, 3 * H) == [(H, 21.0, 11.0, 4.0, 2.0),
                                                                     (2 * H, 22.0, 12.0, 5.0, 3.0)]
        assert repository.aligned_pair_series(s, 3, 4, 0, 3 * H, interval="4h") == [(H, 99.0, 98.0, 9.0, 8.0)]
    engine.dispose()  # close the pooled sqlite connection now, not at GC time (ResourceWarning under -W error)
