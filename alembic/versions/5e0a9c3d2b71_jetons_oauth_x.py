"""jetons OAuth X (messagerie XChat)

Revision ID: 5e0a9c3d2b71
Revises: 7c1e2a9f4b10
Create Date: 2026-12-22 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '5e0a9c3d2b71'
down_revision: str | Sequence[str] | None = '7c1e2a9f4b10'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'x_credentials',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('seed_hash', sa.String(length=64), nullable=False),
        sa.Column('refresh_token', sa.Text(), nullable=False),
        sa.Column('access_token', sa.Text(), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('x_credentials')
