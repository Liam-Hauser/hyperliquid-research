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
