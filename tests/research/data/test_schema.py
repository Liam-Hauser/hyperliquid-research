from research.data.schema import Base, Candle, FundingRateHistory


def test_funding_rate_history_columns():
    table = Base.metadata.tables["funding_rate_history"]
    assert set(table.columns.keys()) == {"id", "coin_id", "server_time", "funding_rate"}
    assert not table.columns["funding_rate"].nullable
    assert not table.columns["coin_id"].nullable
    assert not table.columns["server_time"].nullable


def test_tables_registered_on_metadata():
    table_names = set(Base.metadata.tables.keys())
    assert "funding_rate_history" in table_names
    assert "candles" in table_names


def test_candle_unique_constraint_includes_interval():
    candle_table = Base.metadata.tables["candles"]
    unique_cols = {tuple(c.name for c in uc.columns) for uc in candle_table.constraints
                   if uc.__class__.__name__ == "UniqueConstraint"}
    assert ("coin_id", "interval", "server_time") in unique_cols


def test_funding_rate_history_unique_constraint():
    table = Base.metadata.tables["funding_rate_history"]
    unique_cols = {tuple(c.name for c in uc.columns) for uc in table.constraints
                   if uc.__class__.__name__ == "UniqueConstraint"}
    assert ("coin_id", "server_time") in unique_cols
