import pytest
from sqlalchemy import inspect

from research.marketdata import schema

ORM_CLASSES = [
    schema.Asset,
    schema.Run,
    schema.RunAssetActivity,
    schema.Connection,
    schema.ConnectionSubscription,
    schema.Bbo,
    schema.Trade,
    schema.AssetCtx,
    schema.FundingRate,
]


@pytest.mark.parametrize("cls", ORM_CLASSES, ids=lambda c: c.__tablename__)
def test_orm_columns_match_db(md_engine, cls):
    table = cls.__table__
    inspector = inspect(md_engine)
    db_cols = {c["name"]: c for c in inspector.get_columns(table.name)}

    assert set(table.columns.keys()) == set(db_cols), table.name
    for col in table.columns:
        assert col.nullable == db_cols[col.name]["nullable"], f"{table.name}.{col.name} nullability"

    db_pk = set(inspector.get_pk_constraint(table.name)["constrained_columns"])
    assert {c.name for c in table.primary_key.columns} == db_pk, table.name


def test_md_session_roundtrip(md_session):
    """ORM inserts through the fixture's session (enum + identity columns work)."""
    md_session.add(schema.Run(kind="collector", init_time=1))
    md_session.commit()
    assert md_session.query(schema.Run).count() == 1


def test_md_session_cleaned_between_tests(md_session):
    assert md_session.query(schema.Run).count() == 0
