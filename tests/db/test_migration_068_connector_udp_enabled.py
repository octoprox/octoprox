# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Migration 068 gives connectors a UDP switch, off for every existing one, and the way back drops it."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, make_url, text

from api.db.migrations import alembic_config


@pytest.fixture
def database(migrated_database: str) -> Iterator[str]:
    """The sync URL of a database of its own at revision 067, dropped after the test."""
    admin = create_engine(migrated_database, isolation_level="AUTOCOMMIT")
    name = f"migration_068_{uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(migrated_database).set(database=name).render_as_string(hide_password=False)
    try:
        command.upgrade(alembic_config(url), "067")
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


def test_connectors_get_udp_off_and_the_way_back_drops_it(database: str) -> None:
    engine = create_engine(database)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO projects (id, name, description, username, password, created_at, updated_at) "
                    "VALUES ('p1', 'one', '', 'u', 'pw', now(), now())"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO credentials (id, name, type, config, project_id, created_at, updated_at) "
                    "VALUES ('c1', 'c', 'oxylabs', '{}', 'p1', now(), now())"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO connectors (id, name, config, enabled, project_id, credential_id, created_at, updated_at) "
                    "VALUES ('k1', 'k', '{}', true, 'p1', 'c1', now(), now())"
                )
            )

        command.upgrade(alembic_config(database), "068")

        with engine.connect() as conn:
            assert (
                conn.execute(text("SELECT udp_enabled FROM connectors WHERE id = 'k1'")).scalar()
                is False
            )
        # A connector written by a release that knows no UDP switch gets it off.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO connectors (id, name, config, enabled, project_id, credential_id, created_at, updated_at) "
                    "VALUES ('k2', 'k2', '{}', true, 'p1', 'c1', now(), now())"
                )
            )
            conn.execute(text("UPDATE connectors SET udp_enabled = true WHERE id = 'k1'"))

        # The way back to an older release sets the version back: the next start runs 068 again, keeping the switch.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = '067'"))
        command.upgrade(alembic_config(database), "068")
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT id, udp_enabled FROM connectors ORDER BY id")).all()
        assert [tuple(row) for row in rows] == [("k1", True), ("k2", False)]

        command.downgrade(alembic_config(database), "067")
        assert "udp_enabled" not in _columns(engine, "connectors")
    finally:
        engine.dispose()
