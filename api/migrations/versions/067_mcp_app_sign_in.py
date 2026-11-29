# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in for AI apps: the apps that registered themselves, and each app connection on its token row.

* ``oauth_clients``: one row per app that registered itself at /oauth/register (RFC 7591). Every one is a public client,
  so no secret is kept: its name, redirect URIs, software fields, and when it was first granted a connection. One never
  granted a connection goes after a day; one that was is kept, as its app may come back with the id it holds.
* ``api_tokens.oauth_client_id``, ``resource``, ``refresh_token_hash``, ``previous_refresh_token_hash`` and
  ``refresh_expires_at``: null for every existing token. An app connection is an MCP-only token row naming its app (a
  client document's URL or a registered id) and the resource it was granted for, with its refresh token's hash, the
  hash of the one before it for the grace window, and when the refresh token lapses. ``ix_api_tokens_refresh_token_hash``
  and ``ix_api_tokens_previous_refresh_token_hash`` find a refresh token and ``ix_api_tokens_oauth_client_id`` an app's
  connections; each holds app connections only.

Nullable adds without a default change only the catalogue, but the statement still waits for its lock behind every
reader of the table, and every token lookup would queue behind it. So it waits at most half a second at a time and is
tried again after a pause, as in 066. The partial indexes start empty on a small table, so they are made plainly, as in
062. It is safe to run again.

The downgrade deletes the app connections before it drops their columns, since an older release would take each of
them for a full token.

Revision ID: 067
Revises: 066
Create Date: 2026-11-28
"""

import random
import time
from collections.abc import Sequence

import structlog
from alembic import op
from sqlalchemy import Connection, TextClause, text
from sqlalchemy.exc import DBAPIError

revision: str = "067"
down_revision: str | None = "066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = structlog.get_logger()

_SET_LOCK_TIMEOUT = text("SET lock_timeout = '500ms'")
_RESET_LOCK_TIMEOUT = text("RESET lock_timeout")
# A statement refused its lock in time (lock_not_available), or picked to
# break a deadlock (deadlock_detected), is tried again after a pause drawn
# from this range, in seconds, until this many seconds after its first try.
RETRY_PAUSE_SECONDS = (1.0, 3.0)
RETRY_BUDGET_SECONDS = 600.0
_RETRIED = frozenset({"55P03", "40P01"})

_CREATE_CLIENTS = text("""
CREATE TABLE IF NOT EXISTS oauth_clients (
    id varchar(36) PRIMARY KEY,
    client_name varchar(100) NOT NULL,
    redirect_uris jsonb NOT NULL,
    software_id varchar(255),
    software_version varchar(64),
    created_at timestamp NOT NULL,
    granted_at timestamp
)""")
_ADD_GRANT_COLUMNS = text("""
ALTER TABLE api_tokens
    ADD COLUMN IF NOT EXISTS oauth_client_id varchar(512),
    ADD COLUMN IF NOT EXISTS resource varchar(2048),
    ADD COLUMN IF NOT EXISTS refresh_token_hash varchar(64),
    ADD COLUMN IF NOT EXISTS previous_refresh_token_hash varchar(64),
    ADD COLUMN IF NOT EXISTS refresh_expires_at timestamp
""")
_CREATE_REFRESH_INDEX = text(
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_api_tokens_refresh_token_hash ON api_tokens (refresh_token_hash) "
    "WHERE refresh_token_hash IS NOT NULL"
)
_CREATE_PREVIOUS_REFRESH_INDEX = text(
    "CREATE INDEX IF NOT EXISTS ix_api_tokens_previous_refresh_token_hash ON api_tokens (previous_refresh_token_hash) "
    "WHERE previous_refresh_token_hash IS NOT NULL"
)
_CREATE_CLIENT_INDEX = text(
    "CREATE INDEX IF NOT EXISTS ix_api_tokens_oauth_client_id ON api_tokens (oauth_client_id) "
    "WHERE oauth_client_id IS NOT NULL"
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.execute(_SET_LOCK_TIMEOUT)
        run_statement(bind, "oauth_clients", _CREATE_CLIENTS)
        run_statement(bind, "api_tokens", _ADD_GRANT_COLUMNS)
        for index in (_CREATE_REFRESH_INDEX, _CREATE_PREVIOUS_REFRESH_INDEX, _CREATE_CLIENT_INDEX):
            run_statement(bind, "api_tokens", index)
        bind.execute(_RESET_LOCK_TIMEOUT)


def downgrade() -> None:
    op.execute("DELETE FROM api_tokens WHERE oauth_client_id IS NOT NULL")
    op.execute("DROP INDEX IF EXISTS ix_api_tokens_oauth_client_id")
    op.execute("DROP INDEX IF EXISTS ix_api_tokens_previous_refresh_token_hash")
    op.execute("DROP INDEX IF EXISTS ix_api_tokens_refresh_token_hash")
    op.execute(
        "ALTER TABLE api_tokens DROP COLUMN IF EXISTS oauth_client_id, DROP COLUMN IF EXISTS resource, "
        "DROP COLUMN IF EXISTS refresh_token_hash, DROP COLUMN IF EXISTS previous_refresh_token_hash, "
        "DROP COLUMN IF EXISTS refresh_expires_at"
    )
    op.execute("DROP TABLE IF EXISTS oauth_clients")


def run_statement(bind: Connection, table: str, statement: TextClause) -> None:
    """Run one statement, tried again while its lock on ``table`` is not granted in time or a deadlock picks it."""
    started = time.monotonic()
    attempt = 1
    while True:
        try:
            bind.execute(statement)
            return
        except DBAPIError as error:
            if (
                getattr(error.orig, "pgcode", None) not in _RETRIED
                or time.monotonic() - started > RETRY_BUDGET_SECONDS
            ):
                raise
        logger.warning(
            "Migration statement waiting for a lock; retrying", table=table, attempt=attempt
        )
        time.sleep(random.uniform(*RETRY_PAUSE_SECONDS))
        attempt += 1
