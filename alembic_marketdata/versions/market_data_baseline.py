"""Market-data baseline: the tables this repo reads and writes, as market_making_hyperliquid's chain leaves them

Revision ID: market_data_baseline
Revises:
Create Date: 2026-12-17

One migration that builds, in an empty PostgreSQL + TimescaleDB database, the nine market-data tables at the state of
the private schema repository's head (cebb650c0520), so the collector and the research API can run without it.
Generated from a reflection of a database built by that chain; tests/research/marketdata/test_alembic_marketdata.py
builds this one in a scratch database and compares the two object by object, so a drift fails a test.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "market_data_baseline"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# server_time / local_recv_time are bigint epoch ms, so chunk and compression durations are integer milliseconds and
# each hypertable needs an integer_now function. Every primary-key column must be in segmentby or orderby.
DAY_MS = 86_400_000
COMPRESS_AFTER_MS = 7 * DAY_MS
HYPERTABLES = (  # table, time column, compress_orderby
    ("bbo", "server_time", "server_time DESC, id DESC"),
    ("trades", "server_time", "server_time DESC, tid DESC"),
    ("asset_ctx", "local_recv_time", "local_recv_time DESC, id DESC"),
)
ENUM_TYPES = ("asset_type", "bot_end_reason", "run_kind", "connection_end_reason", "connection_end_initiator",
              "run_asset_activity_type", "subscription_channel", "side_type")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
    op.create_table('assets',
    sa.Column('id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('name', sa.String(length=32), nullable=False),
    sa.Column('asset_index', sa.Integer(), nullable=True),
    sa.Column('sz_decimals', sa.Integer(), nullable=False),
    sa.Column('max_leverage', sa.Integer(), nullable=True),
    sa.Column('is_delisted', sa.Boolean(), server_default=sa.text('false'), nullable=True),
    sa.Column('asset_type', postgresql.ENUM('perpetual', 'spot', 'hip3', 'hip4', name='asset_type'), nullable=False),
    sa.Column('synced_at', sa.BigInteger(), nullable=True),
    sa.Column('only_isolated', sa.Boolean(), server_default=sa.text('false'), nullable=True),
    sa.Column('full_name', sa.String(length=128), nullable=True),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=True),
    sa.Column('first_seen_at', sa.BigInteger(), nullable=False),
    sa.Column('delisted_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id', name='assets_pkey')
    )
    op.create_index('uq_assets_asset_index', 'assets', ['asset_index'], unique=True)
    op.create_index('uq_assets_asset_type_name', 'assets', ['asset_type', 'name'], unique=True)
    op.create_table('runs',
    sa.Column('id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('init_time', sa.BigInteger(), nullable=False),
    sa.Column('ended_time', sa.BigInteger(), nullable=True),
    sa.Column('end_reason', postgresql.ENUM('error', 'shutdown', 'outage', name='bot_end_reason'), nullable=True),
    sa.Column('git_hash', sa.String(length=40), nullable=True),
    sa.Column('notes', sa.String(length=256), nullable=True),
    sa.Column('kind', postgresql.ENUM('collector', 'trader', name='run_kind'), nullable=False),
    sa.PrimaryKeyConstraint('id', name='runs_pkey')
    )
    op.create_table('connections',
    sa.Column('id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('run_id', sa.Integer(), nullable=True),
    sa.Column('init_time', sa.BigInteger(), nullable=False),
    sa.Column('ended_time', sa.BigInteger(), nullable=True),
    sa.Column('end_reason', postgresql.ENUM('close', 'error', 'timeout', 'shutdown', name='connection_end_reason'), nullable=True),
    sa.Column('end_detail', sa.String(length=128), nullable=True),
    sa.Column('num_trades', sa.BigInteger(), server_default=sa.text('0'), nullable=True),
    sa.Column('num_packets', sa.BigInteger(), server_default=sa.text('0'), nullable=True),
    sa.Column('ended_by', postgresql.ENUM('us', 'exchange', 'network', name='connection_end_initiator'), nullable=True),
    sa.ForeignKeyConstraint(['run_id'], ['runs.id'], name='connections_run_id_fkey', deferrable=True),
    sa.PrimaryKeyConstraint('id', name='connections_pkey')
    )
    op.create_index('ix_connections_init_time', 'connections', ['init_time'], unique=False)
    op.create_table('funding_rate',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('coin_id', sa.Integer(), nullable=False),
    sa.Column('server_time', sa.BigInteger(), nullable=False),
    sa.Column('funding_rate', sa.BigInteger(), nullable=False),
    sa.Column('premium', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['coin_id'], ['assets.id'], name='funding_rate_coin_id_fkey', deferrable=True),
    sa.PrimaryKeyConstraint('id', name='funding_rate_pkey')
    )
    op.create_index('uq_funding_rate_coin_id_server_time', 'funding_rate', ['coin_id', 'server_time'], unique=True)
    op.create_table('run_asset_activity',
    sa.Column('id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('run_id', sa.Integer(), nullable=False),
    sa.Column('coin_id', sa.Integer(), nullable=False),
    sa.Column('activity', postgresql.ENUM('quoting', 'collecting', name='run_asset_activity_type'), nullable=False),
    sa.Column('started_at', sa.BigInteger(), nullable=False),
    sa.Column('ended_at', sa.BigInteger(), nullable=True),
    sa.ForeignKeyConstraint(['coin_id'], ['assets.id'], name='run_asset_activity_coin_id_fkey', deferrable=True),
    sa.ForeignKeyConstraint(['run_id'], ['runs.id'], name='run_asset_activity_run_id_fkey', deferrable=True),
    sa.PrimaryKeyConstraint('id', name='run_asset_activity_pkey')
    )
    op.create_index('ix_run_asset_activity_run_id_coin_id', 'run_asset_activity', ['run_id', 'coin_id'], unique=False)
    op.create_index('uq_run_asset_activity_open_interval', 'run_asset_activity', ['run_id', 'coin_id', 'activity'], unique=True, postgresql_where='(ended_at IS NULL)')
    op.create_table('asset_ctx',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('local_recv_time', sa.BigInteger(), nullable=False),
    sa.Column('coin_id', sa.Integer(), nullable=False),
    sa.Column('connection_id', sa.Integer(), nullable=True),
    sa.Column('oracle_px', sa.BigInteger(), nullable=False),
    sa.Column('mark_px', sa.BigInteger(), nullable=False),
    sa.Column('mid_px', sa.BigInteger(), nullable=True),
    sa.Column('impact_bid_px', sa.BigInteger(), nullable=True),
    sa.Column('impact_ask_px', sa.BigInteger(), nullable=True),
    sa.Column('premium', sa.BigInteger(), nullable=True),
    sa.Column('funding', sa.BigInteger(), nullable=False),
    sa.Column('open_interest', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['coin_id'], ['assets.id'], name='asset_ctx_coin_id_fkey', deferrable=True),
    sa.ForeignKeyConstraint(['connection_id'], ['connections.id'], name='asset_ctx_connection_id_fkey', deferrable=True),
    sa.PrimaryKeyConstraint('id', 'local_recv_time', name='asset_ctx_pkey')
    )
    op.create_index('asset_ctx_local_recv_time_idx', 'asset_ctx', [sa.literal_column('local_recv_time DESC')], unique=False)
    op.create_index('ix_asset_ctx_coin_id_local_recv_time', 'asset_ctx', ['coin_id', 'local_recv_time'], unique=False)
    op.create_index('uq_asset_ctx_coin_id_connection_id_local_recv_time', 'asset_ctx', ['coin_id', 'connection_id', 'local_recv_time'], unique=True)
    op.create_table('bbo',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('server_time', sa.BigInteger(), nullable=False),
    sa.Column('coin_id', sa.Integer(), nullable=False),
    sa.Column('connection_id', sa.Integer(), nullable=True),
    sa.Column('local_recv_time', sa.BigInteger(), nullable=False),
    sa.Column('bid_px', sa.BigInteger(), nullable=True),
    sa.Column('bid_sz', sa.BigInteger(), nullable=True),
    sa.Column('bid_n', sa.Integer(), nullable=True),
    sa.Column('ask_px', sa.BigInteger(), nullable=True),
    sa.Column('ask_sz', sa.BigInteger(), nullable=True),
    sa.Column('ask_n', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['coin_id'], ['assets.id'], name='bbo_coin_id_fkey', deferrable=True),
    sa.ForeignKeyConstraint(['connection_id'], ['connections.id'], name='bbo_connection_id_fkey', deferrable=True),
    sa.PrimaryKeyConstraint('id', 'server_time', name='bbo_pkey')
    )
    op.create_index('ix_bbo_coin_id_server_time', 'bbo', ['coin_id', 'server_time'], unique=False)
    op.create_table('connection_subscriptions',
    sa.Column('id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('connection_id', sa.Integer(), nullable=False),
    sa.Column('coin_id', sa.Integer(), nullable=True),
    sa.Column('channel', postgresql.ENUM('l2Book', 'trades', 'bbo', 'orderUpdates', 'userFills', 'userEvents', 'userFundings', 'userNonFundingLedgerUpdates', 'activeAssetCtx', name='subscription_channel'), nullable=False),
    sa.Column('subscribed_at', sa.BigInteger(), nullable=False),
    sa.Column('unsubscribed_at', sa.BigInteger(), nullable=True),
    sa.ForeignKeyConstraint(['coin_id'], ['assets.id'], name='connection_subscriptions_coin_id_fkey', deferrable=True),
    sa.ForeignKeyConstraint(['connection_id'], ['connections.id'], name='connection_subscriptions_connection_id_fkey', deferrable=True),
    sa.PrimaryKeyConstraint('id', name='connection_subscriptions_pkey')
    )
    op.create_index('ix_connection_subscriptions_coin_id', 'connection_subscriptions', ['coin_id'], unique=False)
    op.create_index('ix_connection_subscriptions_connection_id', 'connection_subscriptions', ['connection_id'], unique=False)
    op.create_table('trades',
    sa.Column('coin_id', sa.Integer(), nullable=False),
    sa.Column('connection_id', sa.Integer(), nullable=True),
    sa.Column('tid', sa.BigInteger(), nullable=False),
    sa.Column('server_time', sa.BigInteger(), nullable=False),
    sa.Column('local_recv_time', sa.BigInteger(), nullable=False),
    sa.Column('side', postgresql.ENUM('B', 'A', name='side_type'), nullable=False),
    sa.Column('px', sa.BigInteger(), nullable=False),
    sa.Column('sz', sa.BigInteger(), nullable=False),
    sa.Column('hash', sa.String(length=66), nullable=True),
    sa.Column('buyer', sa.String(length=42), nullable=True),
    sa.Column('seller', sa.String(length=42), nullable=True),
    sa.Column('mid_at_recv', sa.BigInteger(), nullable=True),
    sa.Column('best_bid_at_recv', sa.BigInteger(), nullable=True),
    sa.Column('best_ask_at_recv', sa.BigInteger(), nullable=True),
    sa.ForeignKeyConstraint(['coin_id'], ['assets.id'], name='trades_coin_id_fkey', deferrable=True),
    sa.ForeignKeyConstraint(['connection_id'], ['connections.id'], name='trades_connection_id_fkey', deferrable=True),
    sa.PrimaryKeyConstraint('server_time', 'coin_id', 'tid', name='trades_pkey')
    )
    op.create_index('ix_trades_coin_id_server_time', 'trades', ['coin_id', 'server_time'], unique=False)

    op.execute("CREATE OR REPLACE FUNCTION now_ms() RETURNS BIGINT "
               "LANGUAGE SQL STABLE AS $$ SELECT (EXTRACT(EPOCH FROM now()) * 1000)::BIGINT $$")
    for table, time_column, orderby in HYPERTABLES:
        # no default time index: the source database has one only on asset_ctx, created explicitly above
        op.execute(f"SELECT create_hypertable('{table}', '{time_column}', chunk_time_interval => {DAY_MS}, "
                   f"create_default_indexes => FALSE)")
        op.execute(f"SELECT set_integer_now_func('{table}', 'now_ms')")
        op.execute(f"ALTER TABLE {table} SET (timescaledb.compress, timescaledb.compress_segmentby = 'coin_id', "
                   f"timescaledb.compress_orderby = '{orderby}')")
        op.execute(f"SELECT add_compression_policy('{table}', BIGINT '{COMPRESS_AFTER_MS}')")


def downgrade() -> None:
    for table in ("trades", "connection_subscriptions", "bbo", "asset_ctx", "run_asset_activity", "funding_rate",
                  "connections", "runs", "assets"):
        op.drop_table(table)
    for enum_type in ENUM_TYPES:
        op.execute(f"DROP TYPE IF EXISTS {enum_type}")
    op.execute("DROP FUNCTION IF EXISTS now_ms()")
