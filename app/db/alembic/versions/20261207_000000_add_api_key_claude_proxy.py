"""Add default-off per-key Claude proxy routing and its dashboard settings."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision = "20261207_000000_add_api_key_claude_proxy"
down_revision = "20261103_000000_add_api_key_caveman"
branch_labels = None
depends_on = None


def _new_columns() -> dict[str, tuple[sa.Column, ...]]:
    return {
        "api_keys": (sa.Column("claude_proxy_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),),
        "dashboard_settings": (
            sa.Column("claude_proxy_url", sa.String(), nullable=True),
            sa.Column("claude_proxy_api_key_encrypted", sa.LargeBinary(), nullable=True),
        ),
    }


def _columns(connection: Connection, table_name: str) -> set[str] | None:
    inspector = sa.inspect(connection)
    if not inspector.has_table(table_name):
        return None
    return {str(column["name"]) for column in inspector.get_columns(table_name)}


def upgrade() -> None:
    bind = op.get_bind()
    for table_name, columns in _new_columns().items():
        existing = _columns(bind, table_name)
        if existing is None:
            continue
        missing = [column for column in columns if column.name not in existing]
        if not missing:
            continue
        with op.batch_alter_table(table_name) as batch_op:
            for column in missing:
                batch_op.add_column(column)


def downgrade() -> None:
    bind = op.get_bind()
    for table_name, columns in _new_columns().items():
        existing = _columns(bind, table_name)
        if existing is None:
            continue
        present = [column.name for column in columns if column.name in existing]
        if not present:
            continue
        with op.batch_alter_table(table_name) as batch_op:
            for name in present:
                batch_op.drop_column(name)
