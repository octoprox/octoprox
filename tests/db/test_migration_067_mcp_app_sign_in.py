# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Migration 067 adds the apps that register themselves and the app connection columns, empty for existing tokens.

The way back to 065 keeps only the full tokens: an older release would take a token made for an assistant, or an app
connection, for one.
"""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, make_url, text

from api.db.migrations import alembic_config

GRANT_COLUMNS = {
    "oauth_client_id",
    "resource",
    "refresh_token_hash",
    "previous_refresh_token_hash",
    "refresh_expires_at",
}
INDEXES = {
    "ix_api_tokens_refresh_token_hash",
    "ix_api_tokens_previous_refresh_token_hash",
    "ix_api_tokens_oauth_client_id",
}


@pytest.fixture
def database(migrated_database: str) -> Iterator[str]:
    """The sync URL of a database of its own at revision 066, dropped after the test."""
    admin = create_engine(migrated_database, isolation_level="AUTOCOMMIT")
    name = f"migration_067_{uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(migrated_database).set(database=name).render_as_string(hide_password=False)
    try:
        command.upgrade(alembic_config(url), "066")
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


def _indexes(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'api_tokens'")
            ).scalars()
        )


def test_existing_tokens_stay_tokens_and_the_way_back_drops_it_all(database: str) -> None:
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
                    "INSERT INTO api_tokens (id, user_id, name, token_hash, token_prefix, created_at, mcp_only) VALUES "
                    "('t1', 'u1', 'ci', 'hash-1', 'octo_aaa', now(), false), "
                    "('t2', 'u1', 'assistant', 'hash-2', 'octo_bbb', now(), true)"
                )
            )

        command.upgrade(alembic_config(database), "067")

        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, mcp_only, oauth_client_id, resource, refresh_token_hash, previous_refresh_token_hash, "
                    "refresh_expires_at FROM api_tokens ORDER BY id"
                )
            ).all()
        assert [tuple(row) for row in rows] == [
            ("t1", False, None, None, None, None, None),
            ("t2", True, None, None, None, None, None),
        ]
        assert _columns(engine, "oauth_clients") == {
            "id",
            "client_name",
            "redirect_uris",
            "software_id",
            "software_version",
            "created_at",
            "granted_at",
        }
        assert _indexes(engine) >= INDEXES

        # The way back to an older release sets the version back: the next start runs 067 again.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = '066'"))
        command.upgrade(alembic_config(database), "067")

        command.downgrade(alembic_config(database), "066")
        assert not GRANT_COLUMNS & _columns(engine, "api_tokens")
        assert "mcp_only" in _columns(engine, "api_tokens")
        assert not INDEXES & _indexes(engine)
        assert not _columns(engine, "oauth_clients")
    finally:
        engine.dispose()


def test_the_way_back_to_065_keeps_only_the_full_tokens(database: str) -> None:
    engine = create_engine(database)
    try:
        command.upgrade(alembic_config(database), "067")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) "
                    "VALUES ('u1', 'alice', '', 'editor', true, now(), now())"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO oauth_clients (id, client_name, redirect_uris, created_at, granted_at) "
                    "VALUES ('c1', 'Claude', '[\"https://claude.ai/api/mcp/auth_callback\"]', now(), now())"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO api_tokens (id, user_id, name, token_hash, token_prefix, created_at, mcp_only, "
                    "oauth_client_id, resource, refresh_token_hash, refresh_expires_at) VALUES "
                    "('t1', 'u1', 'ci', 'hash-1', 'octo_aaa', now(), false, null, null, null, null), "
                    "('t2', 'u1', 'assistant', 'hash-2', 'octo_bbb', now(), true, null, null, null, null), "
                    "('t3', 'u1', 'Claude', 'hash-3', 'octo_ccc', now(), true, 'c1', 'https://proxy.example.com/mcp', "
                    "'refresh-3', now() + interval '30 days')"
                )
            )

        command.downgrade(alembic_config(database), "065")

        with engine.connect() as conn:
            assert list(conn.execute(text("SELECT id FROM api_tokens")).scalars()) == ["t1"]

        command.upgrade(alembic_config(database), "067")

        with engine.connect() as conn:
            rows = conn.execute(text("SELECT id, mcp_only, oauth_client_id FROM api_tokens")).all()
            clients = conn.execute(text("SELECT count(*) FROM oauth_clients")).scalar_one()
        assert [tuple(row) for row in rows] == [("t1", False, None)]
        assert clients == 0
    finally:
        engine.dispose()
