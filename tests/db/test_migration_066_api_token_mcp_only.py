# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Migration 066 gives every token the MCP-only flag, off for the tokens that exist: they stay full tokens."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, make_url, text

from api.db.migrations import alembic_config


@pytest.fixture
def database(migrated_database: str) -> Iterator[str]:
    """The sync URL of a database of its own at revision 065, dropped after the test."""
    admin = create_engine(migrated_database, isolation_level="AUTOCOMMIT")
    name = f"migration_066_{uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(migrated_database).set(database=name).render_as_string(hide_password=False)
    try:
        command.upgrade(alembic_config(url), "065")
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


def _columns(engine: Engine, table: str) -> set[str]:
    with engine.connect() as conn:
        found = conn.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_name = :table"),
            {"table": table},
        ).scalars()
        return set(found)


def test_existing_tokens_stay_full_tokens(database: str) -> None:
    engine = create_engine(database)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) "
                    "VALUES ('u1', 'alice', '', 'viewer', true, now(), now())"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO api_tokens (id, user_id, name, token_hash, token_prefix, created_at) VALUES "
                    "('t1', 'u1', 'ci', 'hash-1', 'octo_aaa', now()), ('t2', 'u1', 'cron', 'hash-2', 'octo_bbb', now())"
                )
            )

        command.upgrade(alembic_config(database), "066")

        with engine.connect() as conn:
            flags = conn.execute(text("SELECT id, mcp_only FROM api_tokens ORDER BY id")).all()
        assert [tuple(row) for row in flags] == [("t1", False), ("t2", False)]

        # The way back to an older release sets the version back: the next start runs 066 again.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = '065'"))
        command.upgrade(alembic_config(database), "066")

        command.downgrade(alembic_config(database), "065")
        assert "mcp_only" not in _columns(engine, "api_tokens")
    finally:
        engine.dispose()
