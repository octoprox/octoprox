# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Add tag_metrics: per-project request history by proxy tag and connector.

* ``tag_metrics``: every completed request through a proxy counts on each of the proxy's tags, as the routing snapshot
  had them, under the connector that carried it. Same shape, flush, compaction tiers and retention as host_metrics, and
  rows go with their connector and their project. The tag is the text a person gave, so it is ``text``: a tag longer
  than any limit must never fail a flush.

Like host_metrics, it has an index on ``(project_id, timestamp)`` for the page's read of one project's window, one on
``(project_id, granularity, timestamp)`` for compaction, and one on ``connector_id`` for the cascade. Nothing is
backfilled: history starts with this release.

The new table's foreign keys each take a lock on ``projects`` and ``connectors``, which waits behind every reader of the
table, and every statement on the table would queue behind it. So it waits at most half a second at a time and is tried
again after a pause, as in 064. The indexes are made on the new, empty table, where nothing waits on them. Each step is
safe to run again.

Older releases never write or read the table, so the way back is setting the version back; the downgrade drops it.

Revision ID: 069
Revises: 068
Create Date: 2026-12-17
"""

import random
import time
from collections.abc import Sequence

import structlog
from alembic import op
from sqlalchemy import Connection, TextClause, text
from sqlalchemy.exc import DBAPIError

revision: str = "069"
down_revision: str | None = "068"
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

_CREATE_TAG_METRICS = text("""
CREATE TABLE IF NOT EXISTS tag_metrics (
    id bigserial PRIMARY KEY,
    project_id varchar(36) NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    connector_id varchar(36) NOT NULL REFERENCES connectors (id) ON DELETE CASCADE,
    tag text NOT NULL,
    timestamp timestamp NOT NULL,
    request_count integer NOT NULL DEFAULT 0,
    success_count integer NOT NULL DEFAULT 0,
    failure_count integer NOT NULL DEFAULT 0,
    avg_latency_ms double precision NOT NULL DEFAULT 0,
    bytes_sent bigint NOT NULL DEFAULT 0,
    bytes_received bigint NOT NULL DEFAULT 0,
    granularity integer NOT NULL DEFAULT 60
)""")
_CREATE_PROJECT_TS_INDEX = text(
    "CREATE INDEX IF NOT EXISTS ix_tag_metrics_project_ts ON tag_metrics (project_id, timestamp)"
)
_CREATE_PROJECT_GRANULARITY_TS_INDEX = text(
    "CREATE INDEX IF NOT EXISTS ix_tag_metrics_project_granularity_ts ON tag_metrics (project_id, granularity, timestamp)"
)
_CREATE_CONNECTOR_INDEX = text(
    "CREATE INDEX IF NOT EXISTS ix_tag_metrics_connector_id ON tag_metrics (connector_id)"
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.execute(_SET_LOCK_TIMEOUT)
        run_statement(bind, "connectors", _CREATE_TAG_METRICS)
        run_statement(bind, "tag_metrics", _CREATE_PROJECT_TS_INDEX)
        run_statement(bind, "tag_metrics", _CREATE_PROJECT_GRANULARITY_TS_INDEX)
        run_statement(bind, "tag_metrics", _CREATE_CONNECTOR_INDEX)
        bind.execute(_RESET_LOCK_TIMEOUT)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS tag_metrics")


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
