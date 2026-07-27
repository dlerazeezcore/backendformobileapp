"""add token_epoch to app_users and admin_users — makes sessions revocable

Revision ID: 0051_add_token_epoch
Revises: 0050_drop_otp_codes
Create Date: 2026-07-27 00:00:00

Sessions are stateless HS256 bearer tokens with no server-side record, so until
now nothing could withdraw one after it was issued: "Sign out" only deleted the
client's copy, and a password reset left every other device signed in.

Each account now carries a monotonic ``token_epoch``. It is stamped into every
token minted for that account and re-checked on each authenticated request, so
incrementing the column instantly invalidates every token issued before the bump
— which is what "sign out everywhere" and "reset this user's password" need.

Defaults to 0, and tokens minted before this migration carry no epoch claim and
are read as 0, so EXISTING SESSIONS SURVIVE THE DEPLOY. They only die once
something actually bumps the account's epoch.

This is also what lets the token lifetime become effectively permanent: an
unexpiring token is only safe when it can be revoked.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0051_add_token_epoch"
down_revision = "0050_drop_otp_codes"
branch_labels = None
depends_on = None

_TABLES = ("app_users", "admin_users")


def _existing_columns(inspector: sa.Inspector, table: str) -> set[str]:
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_names = set(inspector.get_table_names())
    for table in _TABLES:
        if table not in table_names:
            continue
        if "token_epoch" in _existing_columns(inspector, table):
            continue
        op.add_column(
            table,
            sa.Column("token_epoch", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_names = set(inspector.get_table_names())
    for table in _TABLES:
        if table not in table_names:
            continue
        if "token_epoch" not in _existing_columns(inspector, table):
            continue
        op.drop_column(table, "token_epoch")
