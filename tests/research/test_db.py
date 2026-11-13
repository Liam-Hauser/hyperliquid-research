import pytest

from research.db import MARKET_DB_ENV, database_url, make_engine, session_factory


def test_database_url_message(monkeypatch):
    monkeypatch.delenv(MARKET_DB_ENV, raising=False)
    with pytest.raises(SystemExit) as exc:
        database_url()
    assert MARKET_DB_ENV in str(exc.value.code)
    monkeypatch.delenv("OTHER_DB_URL", raising=False)
    with pytest.raises(SystemExit, match="OTHER_DB_URL is not set"):
        database_url("OTHER_DB_URL")


def test_database_url_reads_the_named_variable(monkeypatch):
    monkeypatch.setenv("OTHER_DB_URL", "postgresql://u:p@localhost/x")
    assert database_url("OTHER_DB_URL") == "postgresql://u:p@localhost/x"


def test_session_factory_defaults_to_the_market_database(monkeypatch):
    monkeypatch.setenv(MARKET_DB_ENV, "postgresql://u:p@localhost/hl_general")   # no connection is made
    factory = session_factory()
    assert factory.kw["bind"].url.database == "hl_general"
    assert factory.kw["expire_on_commit"] is False
    assert factory.kw["bind"].pool._pre_ping is True


def test_make_engine_passes_extra_arguments_through():
    engine = make_engine("sqlite://", echo=True)
    assert engine.echo is True and engine.pool._pre_ping is True
