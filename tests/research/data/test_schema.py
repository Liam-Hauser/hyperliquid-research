from research.data.schema import Asset, Base, Candle, FundingRateHistory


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


def test_asset_registered_on_metadata():
    assert "assets" in Base.metadata.tables


def test_asset_columns_match_live_reference_schema():
    table = Base.metadata.tables["assets"]
    expected_columns = {
        "id", "name", "asset_index", "sz_decimals", "max_leverage",
        "is_delisted", "asset_type", "synced_at", "only_isolated",
        "full_name", "is_active", "first_seen_at", "delisted_at",
    }
    assert set(table.columns.keys()) == expected_columns
    assert not table.columns["name"].nullable
    assert not table.columns["sz_decimals"].nullable
    assert not table.columns["asset_type"].nullable
    assert not table.columns["first_seen_at"].nullable
    assert table.columns["asset_index"].nullable
    assert table.columns["max_leverage"].nullable


def test_asset_type_enum_does_not_own_the_type():
    # create_type=False is what keeps this migration chain from ever trying
    # to CREATE TYPE/DROP TYPE asset_type -- that type belongs to the
    # reference database's own (different) Alembic chain. This only works
    # as a real guardrail on postgresql.ENUM -- the generic sqlalchemy.Enum
    # silently ignores create_type=False (verified against SQLAlchemy
    # 2.0.52: it still emits CREATE TYPE). If this test is being run against
    # a generic Enum, `create_type` won't even exist as an attribute and
    # this test will error, not just fail -- that's the signal to check
    # the import in schema.py.
    table = Base.metadata.tables["assets"]
    enum_type = table.columns["asset_type"].type
    assert enum_type.create_type is False
    assert set(enum_type.enums) == {"perpetual", "spot", "hip3", "hip4"}


def test_asset_unique_constraints():
    table = Base.metadata.tables["assets"]
    unique_cols = {tuple(c.name for c in uc.columns) for uc in table.constraints
                   if uc.__class__.__name__ == "UniqueConstraint"}
    assert ("asset_index",) in unique_cols
    assert ("asset_type", "name") in unique_cols


def test_coin_id_fk_declarations_are_deferrable_and_named():
    # Must match the live migration's actual FK constraints exactly (Task 4)
    # -- a mismatch here makes every future `alembic revision --autogenerate`
    # propose a spurious drop/recreate of the constraint.
    for table_name, expected_fk_name in [
        ("funding_rate_history", "funding_rate_history_coin_id_fkey"),
        ("candles", "candles_coin_id_fkey"),
    ]:
        table = Base.metadata.tables[table_name]
        fks = list(table.columns["coin_id"].foreign_keys)
        assert len(fks) == 1
        assert fks[0].constraint.deferrable is True
        assert fks[0].constraint.name == expected_fk_name
