"""drop funding_rate_history

Funding now lives in the market-data database (`funding_rate` table, read via
research.marketdata.data.load_funding). Downgrade recreates the table as it was
(columns of 01e785e5d6b2, FK of fd22e278e14f), empty.

Revision ID: a7c3e91d5b40
Revises: fd22e278e14f
Create Date: 2026-12-06 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a7c3e91d5b40'
down_revision = 'fd22e278e14f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table('funding_rate_history')


def downgrade() -> None:
    op.create_table('funding_rate_history',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('coin_id', sa.Integer(), nullable=False),
    sa.Column('server_time', sa.BigInteger(), nullable=False),
    sa.Column('funding_rate', sa.Float(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('coin_id', 'server_time')
    )
    op.create_foreign_key('funding_rate_history_coin_id_fkey', 'funding_rate_history', 'assets', ['coin_id'], ['id'], deferrable=True)
