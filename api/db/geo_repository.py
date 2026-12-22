# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Repositories for IP attribution: databases, observations, aggregates and runtime settings."""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

import structlog
from sqlalchemy import (
    BigInteger,
    Boolean,
    Integer,
    Select,
    String,
    Table,
    and_,
    any_,
    case,
    column,
    delete,
    func,
    literal_column,
    or_,
    select,
    text,
    true,
    update,
    values,
)
from sqlalchemy import (
    cast as cast_sql,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from api.core import utc_now
from api.db.filters import any_of, array_of, none_of, rows_of
from api.db.models import (
    ConnectorExitIpModel,
    ConnectorModel,
    GeoDatabaseBlobModel,
    GeoDatabaseModel,
    GeoSettingsModel,
    IpObservationModel,
    ProjectModel,
    ProxyModel,
)
from api.geo.models import (
    JUDGEMENT_SOURCE,
    META_DISCOVERED_IP,
    ExitJudgement,
    GeoDatabaseFormat,
    GeoDatabaseKind,
    GeoDatabaseRecord,
    GeoDatabaseSource,
    GeoSettings,
    GeoVendor,
    IpObservation,
)
from api.models.proxy import ProxyStatus

logger = structlog.get_logger()

# A page's total is counted no further than this past the page: enough to keep
# paging without meeting an end, and a short index read however large the
# history grows. The exact total is a separate count, asked for explicitly.
COUNT_CAP = 10_000
# An exact count under a filter no index serves reads the whole table, and a
# log page under a value with no recent rows reads all the newer history; past
# this either is called off rather than left to load the database.
READ_TIMEOUT_MS = 30_000
_QUERY_CANCELED = "57014"
# Exit sharing folds each IP into bigint masks of connectors, this many to a word so the sign bit stays clear.
_MASK_BITS = 63
# Exit sharing's grouping by IP: at the default 4MB a busy project's window mostly spills to disk.
_SHARING_WORK_MEM = "64MB"


def _verdict_clauses(m: type[IpObservationModel] | type[ConnectorExitIpModel], verdict: str | None) -> list[Any]:
    """The rows a verdict label selects: the country badge the tables show, from the country claim and its verdict.

    The state and city verdicts do not move it: an exit right at the country is usable there whatever its city.
    """
    if verdict == "contradicted":
        return [m.country_conflict.is_(True)]
    if verdict == "confirmed":
        return [m.country_conflict.is_(False)]
    if verdict == "open":
        return [m.claimed_country.is_not(None), m.country_conflict.is_(None)]
    if verdict == "no_claim":
        return [m.claimed_country.is_(None)]
    return []


@dataclass
class ExitSighting:
    """One batch's worth of sightings of one (connector, IP), ready to upsert.

    ``count`` is hand-outs only; the remaining fields are the state of the
    newest observation in the batch, whatever its source.
    """

    first_seen: datetime
    last_seen: datetime
    count: int = 1
    country: str | None = None
    proxy_id: str | None = None
    source: str | None = None
    claimed_country: str | None = None
    resolved_source: str | None = None
    country_conflict: bool | None = None
    claimed_state: str | None = None
    claimed_city: str | None = None
    resolved_state: str | None = None
    resolved_city: str | None = None
    state_conflict: bool | None = None
    city_conflict: bool | None = None

    @classmethod
    def fold(cls, sightings: Iterable[tuple[IpObservation, bool]]) -> dict[tuple[str, str], ExitSighting]:
        """Observations, each with whether it is a hand-out, as one exit per (connector, IP); one without a connector has none.

        Only hand-outs move the count, and the newest observation sets the exit's latest state.
        """
        exits: dict[tuple[str, str], ExitSighting] = {}
        for o, hand_out in sightings:
            if not o.connector_id:
                continue
            key = (o.connector_id, o.ip)
            current = exits.get(key)
            if current is None:
                current = exits[key] = cls(first_seen=o.observed_at, last_seen=o.observed_at, count=1 if hand_out else 0)
                current.observe(o)
                continue
            if hand_out:
                current.count += 1
            if o.observed_at < current.first_seen:
                current.first_seen = o.observed_at
            if o.observed_at >= current.last_seen:
                current.observe(o)
        return exits

    def observe(self, o: IpObservation) -> None:
        """Take ``o``'s state as the exit's latest: when it was seen, who held it, what was claimed and the verdict."""
        self.last_seen = o.observed_at
        self.country = o.resolved_country or self.country
        self.proxy_id = o.proxy_id
        self.source = o.source.value
        self.claimed_country = o.claimed_country
        self.resolved_source = o.resolved_source.value if o.resolved_source else None
        self.country_conflict = o.country_conflict
        self.claimed_state = o.claimed_state
        self.claimed_city = o.claimed_city
        self.resolved_state = o.resolved_state
        self.resolved_city = o.resolved_city
        self.state_conflict = o.state_conflict
        self.city_conflict = o.city_conflict


class GeoSettingsRepository:
    """The single ``geo_settings`` row (see ``GeoSettingsModel``)."""

    _COLUMNS = (
        "default_conflict_rule",
        "default_city_radius_km",
        "echo_url",
        "echo_ip_path",
        "echo_country_path",
        "echo_state_path",
        "echo_city_path",
        "echo_timeout_seconds",
        "health_check_attribution",
        "preflight_session_ttl_seconds",
        "preflight_max_attempts",
        "observation_retention_days",
        "exit_ip_retention_days",
    )

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self) -> GeoSettings | None:
        result = await self._session.execute(
            select(GeoSettingsModel).where(GeoSettingsModel.id == 1)
        )
        model = result.scalar_one_or_none()
        if model is None:
            return None
        values: dict[str, Any] = {name: getattr(model, name) for name in self._COLUMNS}
        return GeoSettings(**values)

    async def save(self, settings: GeoSettings, updated_by: str | None = None) -> None:
        values: dict[str, Any] = {name: getattr(settings, name) for name in self._COLUMNS}
        values["default_conflict_rule"] = settings.default_conflict_rule.value
        values["updated_by"] = updated_by
        values["updated_at"] = utc_now()
        statement = pg_insert(GeoSettingsModel).values(id=1, **values)
        statement = statement.on_conflict_do_update(
            index_elements=[GeoSettingsModel.id], set_=values
        )
        await self._session.execute(statement)
        await self._session.flush()


class GeoDatabaseRepository:
    """Rows of ``geo_databases`` plus the bytes in ``geo_database_blobs``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_all(self) -> list[GeoDatabaseRecord]:
        result = await self._session.execute(
            select(GeoDatabaseModel).order_by(
                GeoDatabaseModel.priority, GeoDatabaseModel.created_at
            )
        )
        return [self._to_domain(m) for m in result.scalars().all()]

    async def get_by_id(self, database_id: str) -> GeoDatabaseRecord | None:
        result = await self._session.execute(
            select(GeoDatabaseModel).where(GeoDatabaseModel.id == database_id)
        )
        model = result.scalar_one_or_none()
        return self._to_domain(model) if model is not None else None

    async def create(self, record: GeoDatabaseRecord, blob: bytes | None) -> GeoDatabaseRecord:
        model = GeoDatabaseModel(
            **self._columns(record), created_at=record.created_at, updated_at=record.updated_at
        )
        self._session.add(model)
        # Two flushes: without a mapped relationship the unit of work does not
        # know the blob depends on the row, so it must land first.
        await self._session.flush()
        if blob is not None:
            self._session.add(GeoDatabaseBlobModel(database_id=record.id, data=blob))
            await self._session.flush()
        return record

    async def update(
        self, record: GeoDatabaseRecord, blob: bytes | None = None
    ) -> GeoDatabaseRecord:
        result = await self._session.execute(
            select(GeoDatabaseModel).where(GeoDatabaseModel.id == record.id)
        )
        model = result.scalar_one_or_none()
        if model is None:
            return record
        for key, value in self._columns(record).items():
            if key == "id":
                continue
            setattr(model, key, value)
        model.version = model.version + 1
        model.updated_at = utc_now()
        record.version = model.version
        record.updated_at = model.updated_at
        if blob is not None:
            await self._session.execute(
                delete(GeoDatabaseBlobModel).where(GeoDatabaseBlobModel.database_id == record.id)
            )
            self._session.add(GeoDatabaseBlobModel(database_id=record.id, data=blob))
        await self._session.flush()
        return record

    async def delete(self, database_id: str) -> bool:
        result = await self._session.execute(
            delete(GeoDatabaseModel).where(GeoDatabaseModel.id == database_id)
        )
        return bool(result.rowcount and result.rowcount > 0)  # type: ignore[attr-defined]

    async def blob_ids(self) -> set[str]:
        """Ids of the rows that have their bytes stored (without reading them)."""
        result = await self._session.execute(select(GeoDatabaseBlobModel.database_id))
        return set(result.scalars().all())

    async def get_blob(self, database_id: str) -> bytes | None:
        result = await self._session.execute(
            select(GeoDatabaseBlobModel.data).where(GeoDatabaseBlobModel.database_id == database_id)
        )
        data = result.scalar_one_or_none()
        return bytes(data) if data is not None else None

    @staticmethod
    def _columns(record: GeoDatabaseRecord) -> dict[str, Any]:
        return {
            "id": record.id,
            "name": record.name,
            "vendor": record.vendor.value,
            "kind": record.kind.value,
            "format": record.format.value,
            "source": record.source.value,
            "enabled": record.enabled,
            "priority": record.priority,
            "path": record.path,
            "sha256": record.sha256,
            "size_bytes": record.size_bytes,
            "database_type": record.database_type,
            "build_epoch": record.build_epoch,
            "record_count": record.record_count,
            "ip_version": record.ip_version,
            "languages": list(record.languages),
            "description": record.description,
            "attribution": record.attribution,
            "update_url": record.update_url,
            "update_interval_hours": record.update_interval_hours,
            "update_auth": dict(record.update_auth),
            "update_paused": record.update_paused,
            "last_update_at": record.last_update_at,
            "last_update_error": record.last_update_error,
            "uploaded_by": record.uploaded_by,
            "version": record.version,
        }

    @staticmethod
    def _to_domain(model: GeoDatabaseModel) -> GeoDatabaseRecord:
        return GeoDatabaseRecord(
            id=model.id,
            name=model.name,
            vendor=GeoVendor(model.vendor),
            kind=GeoDatabaseKind(model.kind),
            format=GeoDatabaseFormat(model.format),
            source=GeoDatabaseSource(model.source),
            enabled=model.enabled,
            priority=model.priority,
            path=model.path,
            sha256=model.sha256,
            size_bytes=model.size_bytes,
            database_type=model.database_type,
            build_epoch=model.build_epoch,
            record_count=model.record_count,
            ip_version=model.ip_version,
            languages=list(model.languages or []),
            description=model.description,
            attribution=model.attribution,
            update_url=model.update_url,
            update_interval_hours=model.update_interval_hours,
            update_auth=dict(model.update_auth or {}),
            update_paused=model.update_paused,
            last_update_at=model.last_update_at,
            last_update_error=model.last_update_error,
            uploaded_by=model.uploaded_by,
            version=model.version,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )


# --- blob storage housekeeping ----------------------------------------------------------
#
# Postgres never overwrites in place: a replaced or removed database file stays on
# disk as dead TOAST tuples, and autovacuum only makes that space reusable, so the
# table would settle at twice the files it holds. Every ``geo_update`` job sweeps
# it and rewrites it when it holds well more than its files. It has one
# row per database and is read only when an instance syncs a file, so the
# exclusive lock of a second or two goes unnoticed, and a table left bloated until
# the next sweep costs nothing but disk.
#
# A rewrite keeps every row version a transaction still running anywhere in the
# database could see, so a file dropped moments before a sweep can survive it; the
# next sweep, an hour on, takes it. The sweep runs before the tick's downloads for
# the same reason: right after one replaced a file, it would copy the old one over.

_BLOB_TABLE = GeoDatabaseBlobModel.__tablename__
# Rewritten when the table holds a tenth more than its files (and at least a MiB
# more); a compact one carries about 4% of page and TOAST overhead.
_BLOAT_FRACTION = 0.1
_BLOAT_FLOOR_BYTES = 1024 * 1024

# The rewrite, then a plain VACUUM. The rewrite leaves the TOAST table's dead-row
# count as it was and never sets last_vacuum, so the system page would keep
# reporting the bloat it removed; the plain pass resets both, and on a table just
# rewritten it has nothing to do.
_RECLAIM_SQL = (text(f"VACUUM FULL {_BLOB_TABLE}"), text(f"VACUUM (ANALYZE) {_BLOB_TABLE}"))
# The table on disk against the files in it; pg_column_size reads the TOAST
# pointer and fetches nothing.
_BLOB_BYTES_SQL = text(
    f"SELECT pg_total_relation_size('{_BLOB_TABLE}'), "
    f"(SELECT coalesce(sum(pg_column_size(data)), 0) FROM {_BLOB_TABLE})"
)


async def reclaim_blob_space(conn: AsyncConnection) -> None:
    """Rewrite the blob table if it holds far more than its files, logging what it gave back.

    ``conn`` must be in autocommit, since VACUUM cannot run in a transaction.
    """
    stored, files = (await conn.execute(_BLOB_BYTES_SQL)).one()
    if not _bloated(stored, files):
        return
    for statement in _RECLAIM_SQL:
        await conn.execute(statement)
    after, files_after = (await conn.execute(_BLOB_BYTES_SQL)).one()
    if _bloated(after, files_after):
        # Rewritten again on every sweep until whatever kept the old bytes lets go.
        logger.warning(
            "IP database storage still bloated after a rewrite: a long-running transaction holds the old files,"
            " or the database role does not own the table",
            before_bytes=stored,
            after_bytes=after,
            file_bytes=files_after,
        )
    else:
        logger.info("IP database storage reclaimed", before_bytes=stored, after_bytes=after, file_bytes=files_after)


def _bloated(stored: int, files: int) -> bool:
    return stored - files > files * _BLOAT_FRACTION + _BLOAT_FLOOR_BYTES


class ObservationRepository:
    """Raw ``ip_observations`` rows and the ``connector_exit_ips`` aggregate."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def insert_many(self, observations: list[IpObservation]) -> int:
        """Bulk insert one batch, each session ID cut to its column's width; the caller commits."""
        if not observations:
            return 0
        # The column's width: a client's -sessid- can be any length, and one
        # value too long would fail its whole batch at every delivery.
        session_width = cast(String, IpObservationModel.__table__.c.session_id.type).length
        rows = [
            {
                "observed_at": o.observed_at,
                "proxy_id": o.proxy_id,
                "connector_id": o.connector_id,
                "project_id": o.project_id,
                "session_id": o.session_id[:session_width] if o.session_id is not None else None,
                "source": o.source.value,
                "ip": o.ip,
                "claimed_country": o.claimed_country,
                "endpoint_country": o.endpoint_country,
                "resolved_country": o.resolved_country,
                "resolved_source": o.resolved_source.value if o.resolved_source else None,
                "country_conflict": o.country_conflict,
                "claimed_state": o.claimed_state,
                "claimed_city": o.claimed_city,
                "resolved_state": o.resolved_state,
                "resolved_city": o.resolved_city,
                "state_conflict": o.state_conflict,
                "city_conflict": o.city_conflict,
            }
            for o in observations
        ]
        # NULLs rendered, or the ORM's bulk insert leaves a row's None columns out: a statement per set of them.
        await self._session.execute(pg_insert(IpObservationModel).execution_options(render_nulls=True), rows)
        return len(rows)

    @staticmethod
    def _filtered(
        query: Any,
        *,
        connector_id: str | None = None,
        proxy_id: str | None = None,
        project_id: str | None = None,
        source: str | None = None,
        ip: str | None = None,
        claimed_country: str | None = None,
        resolved_country: str | None = None,
        verdict: str | None = None,
        conflicts_only: bool = False,
        until: datetime | None = None,
    ) -> Any:
        """The observation filters the history page offers, applied server side.

        The table can hold millions of rows, so each filter narrows the query itself; ``verdict`` is the label the page
        shows (see :func:`_verdict_clauses`), and ``until`` starts the history at that moment instead of now.
        """
        m = IpObservationModel
        if connector_id:
            query = query.where(m.connector_id == connector_id)
        if proxy_id:
            query = query.where(m.proxy_id == proxy_id)
        if project_id:
            query = query.where(m.project_id == project_id)
        if source:
            query = query.where(m.source == source)
        if ip:
            query = query.where(m.ip == ip)
        if claimed_country:
            query = query.where(m.claimed_country == claimed_country.upper())
        if resolved_country:
            query = query.where(m.resolved_country == resolved_country.upper())
        if until is not None:
            query = query.where(m.observed_at <= until)
        query = query.where(*_verdict_clauses(m, "contradicted" if conflicts_only else verdict))
        return query

    async def _capped_total(self, matching: Select[Any], *, offset: int, limit: int, found: int) -> tuple[int, bool]:
        """How many rows ``matching`` selects, counted at most COUNT_CAP past ``offset``, and whether that is exact.

        Short of exact the total is ``offset + COUNT_CAP``, a lower bound that always leaves a next page; a short page
        is the end and counts nothing, and a page past the end is recounted from the start.

        Args:
            found: how many rows the page at ``offset`` and ``limit`` held.
        """
        if found < limit:
            if found or not offset:
                return offset + found, True
        else:
            window = matching.offset(offset).limit(COUNT_CAP + 1).subquery()
            seen = int((await self._session.execute(select(func.count()).select_from(window))).scalar_one())
            if seen > COUNT_CAP:
                return offset + COUNT_CAP, False
            if seen or not offset:
                return offset + seen, True
        head = matching.limit(offset).subquery()
        return int((await self._session.execute(select(func.count()).select_from(head))).scalar_one()), True

    async def _time_limited[T](self, read: Callable[[], Awaitable[T]]) -> T | None:
        """What ``read`` returns, or None when one of its statements ran past ``READ_TIMEOUT_MS``.

        The time limit lives in a savepoint that is always rolled back, so the caller's transaction is left as it was.
        """
        savepoint = await self._session.begin_nested()
        try:
            await self._session.execute(select(func.set_config("statement_timeout", str(READ_TIMEOUT_MS), True)))
            result = await read()
        except DBAPIError as exc:
            await savepoint.rollback()
            if getattr(exc.orig, "sqlstate", None) != _QUERY_CANCELED:
                raise
            return None
        await savepoint.rollback()
        return result

    async def _exact_total(self, matching: Select[Any]) -> int | None:
        """How many rows ``matching`` selects, or None when counting ran past ``READ_TIMEOUT_MS``."""

        async def count() -> int:
            return int((await self._session.execute(select(func.count()).select_from(matching.subquery()))).scalar_one())

        return await self._time_limited(count)

    async def _plan_for_the_values(self) -> None:
        """Plan the transaction's further queries for their own filter values, never from a cached generic plan.

        A generic plan picks one way for every value: it would sort all of a busy proxy's rows, or walk the whole history for a rare one.
        """
        await self._session.execute(select(func.set_config("plan_cache_mode", "force_custom_plan", True)))

    async def recent(
        self, *, limit: int = 100, offset: int = 0, **filters: Any
    ) -> tuple[list[dict[str, Any]], int, bool] | None:
        """One page of observations, newest first, how many match, and whether that count is exact; None past ``READ_TIMEOUT_MS``.

        The count stops ``COUNT_CAP`` rows past the page.
        """
        await self._plan_for_the_values()
        return await self._time_limited(lambda: self._page(limit=limit, offset=offset, **filters))

    async def _page(self, *, limit: int, offset: int, **filters: Any) -> tuple[list[dict[str, Any]], int, bool]:
        m = IpObservationModel
        page = self._filtered(select(m), **filters).order_by(m.observed_at.desc(), m.id.desc()).offset(offset).limit(limit)
        found = (await self._session.execute(page)).scalars().all()
        total, exact = await self._capped_total(
            self._filtered(select(literal_column("1")).select_from(m), **filters), offset=offset, limit=limit, found=len(found)
        )
        rows = [
            {
                "id": o.id,
                "observed_at": o.observed_at,
                "proxy_id": o.proxy_id,
                "connector_id": o.connector_id,
                "project_id": o.project_id,
                "session_id": o.session_id,
                "source": o.source,
                "ip": o.ip,
                "claimed_country": o.claimed_country,
                "endpoint_country": o.endpoint_country,
                "resolved_country": o.resolved_country,
                "resolved_source": o.resolved_source,
                "country_conflict": o.country_conflict,
                "claimed_state": o.claimed_state,
                "claimed_city": o.claimed_city,
                "resolved_state": o.resolved_state,
                "resolved_city": o.resolved_city,
                "state_conflict": o.state_conflict,
                "city_conflict": o.city_conflict,
            }
            for o in found
        ]
        return rows, total, exact

    async def count_matching(self, **filters: Any) -> int | None:
        """The exact number of observations under ``filters`` (see :meth:`_exact_total`)."""
        await self._plan_for_the_values()
        return await self._exact_total(self._filtered(select(literal_column("1")).select_from(IpObservationModel), **filters))

    async def exit_accuracy(
        self,
        *,
        connector_ids: list[str] | None = None,
        since: datetime | None = None,
        pooled: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        """Per connector: distinct exits seen in the window and how their vendor claims were judged, per level; for the
        ``pooled`` connectors (fixed exits), the exits their rows hold now instead, however long ago each was seen.

        Each exit counts once, with the verdict of its latest observation. The window is read once, since on a busy
        project each read is mostly disk: every exit counts towards its connector's totals row, and a contradicted
        exit also towards one row per level it was contradicted at, by what was claimed and what was observed.
        """
        if connector_ids is not None and not connector_ids:
            return []
        m = ConnectorExitIpModel
        levels = {
            "country": (m.claimed_country, m.country, m.country_conflict),
            "state": (m.claimed_state, m.resolved_state, m.state_conflict),
            "city": (m.claimed_city, m.resolved_city, m.city_conflict),
        }
        # The rows an exit counts towards: the totals (no level), and each level whose verdict is a contradiction.
        counted_in = (
            values(
                column("level", String),
                column("claimed", String),
                column("observed", String),
                column("counted", Boolean),
                name="counted_in",
            )
            .data([(None, None, None, True), *((level, *judged) for level, judged in levels.items())])
            .lateral()
        )
        verdicts = {
            f"{level}_{verdict}": func.count().filter(condition)
            for level, (claimed, _observed, conflict) in levels.items()
            for verdict, condition in (
                ("claimed", claimed.is_not(None)),
                ("confirmed", conflict.is_(False)),
                ("contradicted", conflict.is_(True)),
                ("open", and_(claimed.is_not(None), conflict.is_(None))),
            )
        }
        query = (
            select(
                m.connector_id,
                counted_in.c.level,
                counted_in.c.claimed,
                counted_in.c.observed,
                func.count().label("exits"),
                *(count.label(name) for name, count in verdicts.items()),
            )
            .select_from(m)
            .join(counted_in, true())
            .where(counted_in.c.counted)
            .group_by(m.connector_id, counted_in.c.level, counted_in.c.claimed, counted_in.c.observed)
        )
        if connector_ids is not None:
            query = query.where(any_of(m.connector_id, connector_ids))
        windowed = m.last_seen >= since if since is not None else true()
        if pooled:
            held_now = (
                select(literal_column("1"))
                .where(
                    ProxyModel.connector_id == m.connector_id,
                    ProxyModel.metadata_[META_DISCOVERED_IP].as_string() == m.ip,
                    ProxyModel.status.not_in([ProxyStatus.DRAINING.value, ProxyStatus.TERMINATING.value]),
                )
                .exists()
            )
            fixed = sorted(pooled)
            query = query.where(
                or_(and_(any_of(m.connector_id, fixed), held_now), and_(none_of(m.connector_id, fixed), windowed))
            )
        elif since is not None:
            query = query.where(windowed)
        found = (await self._session.execute(query)).all()
        rows = {
            row.connector_id: {
                "connector_id": row.connector_id,
                "exits": int(row.exits),
                **{
                    level: {verdict: int(getattr(row, f"{level}_{verdict}")) for verdict in ("claimed", "confirmed", "contradicted", "open")}
                    for level in levels
                },
                "breakdown": [],
            }
            for row in found
            if row.level is None
        }
        for row in found:
            if row.level is not None:
                rows[row.connector_id]["breakdown"].append(
                    {"level": row.level, "claimed": row.claimed, "observed": row.observed, "exits": int(row.exits)}
                )
        for entry in rows.values():
            entry["breakdown"].sort(key=lambda b: -b["exits"])
        return list(rows.values())

    async def delete_expired(self, now: datetime, default_days: int, project_days: Mapping[str, int]) -> int:
        """Delete the observations past their retention, a project's own days where it set them; 0 days keeps forever.

        Rows of a project not in ``project_days``, of no project or of a deleted one follow ``default_days``.
        """
        m = IpObservationModel
        own: dict[int, list[str]] = {}
        for project_id, days in sorted(project_days.items()):
            if days != default_days:
                own.setdefault(days, []).append(project_id)
        statements = [
            delete(m).where(m.observed_at < now - timedelta(days=days), any_of(m.project_id, project_ids))
            for days, project_ids in own.items()
            if days > 0
        ]
        if default_days > 0:
            rest = delete(m).where(m.observed_at < now - timedelta(days=default_days))
            if own:
                others = [project_id for project_ids in own.values() for project_id in project_ids]
                rest = rest.where(or_(m.project_id.is_(None), none_of(m.project_id, others)))
            statements.append(rest)
        deleted = 0
        for statement in statements:
            # The ORM can't evaluate ANY/ALL in Python, so it would sync the session by RETURNING every deleted id.
            result = await self._session.execute(statement.execution_options(synchronize_session=False))
            deleted += int(result.rowcount or 0)  # type: ignore[attr-defined]
        return deleted

    async def unlogged_project_ids(self) -> set[str]:
        """The projects whose sightings get no observation log row (``observation_log`` off)."""
        result = await self._session.execute(select(ProjectModel.id).where(ProjectModel.observation_log.is_(False)))
        return set(result.scalars().all())

    async def existing_connector_ids(self, connector_ids: set[str]) -> set[str]:
        """Which of ``connector_ids`` still exist. Aggregates cascade with connectors, so
        sightings of a connector deleted since they were made must not be written."""
        if not connector_ids:
            return set()
        result = await self._session.execute(
            select(ConnectorModel.id).where(any_of(ConnectorModel.id, connector_ids))
        )
        return {row[0] for row in result.all()}

    # --- distinct exits per connector -----------------------------------------------------

    _LATEST_STATE = (
        "proxy_id", "source", "claimed_country", "resolved_source", "country_conflict",
        "claimed_state", "claimed_city", "resolved_state", "resolved_city", "state_conflict", "city_conflict",
    )

    async def add_exit_ips(self, exits: dict[tuple[str, str], ExitSighting]) -> None:
        """Upsert (connector, ip) rows: first sighting kept, last sighting and count advanced, in the caller's transaction.

        The latest-state columns move only for a batch whose newest sighting is at least as new: out of order, nothing rolls back.
        """
        if not exits:
            return
        m = ConnectorExitIpModel
        names = ["connector_id", "ip", "first_seen", "last_seen", "sightings", "country", *self._LATEST_STATE]
        # The batch as one array per column, unnested: one statement and one execution whatever its size, where a
        # VALUES list would be new SQL text for every size and each pooled connection keeps up to a hundred planned.
        # In key order, so two workers writing overlapping exits lock them in the same order: one waits for the
        # other, where opposite orders would each hold a row the other wants, a deadlock Postgres ends by failing one.
        sighted = rows_of(
            "sighted",
            {name: getattr(m, name) for name in names},
            (
                (
                    connector_id,
                    ip,
                    sighting.first_seen,
                    sighting.last_seen,
                    sighting.count,
                    sighting.country,
                    *(getattr(sighting, name) for name in self._LATEST_STATE),
                )
                for (connector_id, ip), sighting in sorted(exits.items(), key=lambda item: item[0])
            ),
        )
        statement = pg_insert(m).from_select(names, select(*(sighted.c[name] for name in names)))
        newer = statement.excluded.last_seen >= m.last_seen
        statement = statement.on_conflict_do_update(
            index_elements=[m.connector_id, m.ip],
            set_={
                "first_seen": func.least(m.first_seen, statement.excluded.first_seen),
                "last_seen": func.greatest(m.last_seen, statement.excluded.last_seen),
                "sightings": m.sightings + statement.excluded.sightings,
                "country": func.coalesce(statement.excluded.country, m.country),
                **{
                    name: case((newer, getattr(statement.excluded, name)), else_=getattr(m, name))
                    for name in self._LATEST_STATE
                },
            },
        )
        await self._session.execute(statement)

    async def apply_judgements(self, judgements: list[ExitJudgement]) -> int:
        """Rewrite the latest verdict, with its claim, of exits already on record; how many rows changed.

        Only the row the judged proxy holds, only when no older than its last sighting; no row is made and no sighting moves.
        """
        newest: dict[tuple[str, str, str], ExitJudgement] = {}
        for j in sorted(judgements, key=lambda j: j.judged_at):
            if j.connector_id:
                newest[(j.connector_id, j.ip, j.proxy_id)] = j
        if not newest:
            return 0
        table = cast("Table", ConnectorExitIpModel.__table__)
        judged = rows_of(
            "judged",
            {
                "connector_id": table.c.connector_id,
                "ip": table.c.ip,
                "proxy_id": table.c.proxy_id,
                "judged_at": table.c.last_seen,
                "claimed_country": table.c.claimed_country,
                "country": table.c.country,
                "resolved_source": table.c.resolved_source,
                "country_conflict": table.c.country_conflict,
                "claimed_state": table.c.claimed_state,
                "claimed_city": table.c.claimed_city,
                "resolved_state": table.c.resolved_state,
                "resolved_city": table.c.resolved_city,
                "state_conflict": table.c.state_conflict,
                "city_conflict": table.c.city_conflict,
            },
            (
                (
                    j.connector_id,
                    j.ip,
                    j.proxy_id,
                    j.judged_at,
                    j.claimed_country,
                    j.resolved_country,
                    j.resolved_source.value if j.resolved_source else None,
                    j.country_conflict,
                    j.claimed_state,
                    j.claimed_city,
                    j.resolved_state,
                    j.resolved_city,
                    j.state_conflict,
                    j.city_conflict,
                )
                # In key order, like the exit upserts in the same transaction.
                for _key, j in sorted(newest.items(), key=lambda item: item[0])
            ),
        )
        statement = (
            update(table)
            .where(
                table.c.connector_id == judged.c.connector_id,
                table.c.ip == judged.c.ip,
                table.c.last_seen <= judged.c.judged_at,
                or_(table.c.proxy_id.is_(None), table.c.proxy_id == judged.c.proxy_id),
            )
            .values(
                source=JUDGEMENT_SOURCE,
                claimed_country=judged.c.claimed_country,
                country=func.coalesce(judged.c.country, table.c.country),
                resolved_source=judged.c.resolved_source,
                country_conflict=judged.c.country_conflict,
                claimed_state=judged.c.claimed_state,
                claimed_city=judged.c.claimed_city,
                resolved_state=judged.c.resolved_state,
                resolved_city=judged.c.resolved_city,
                state_conflict=judged.c.state_conflict,
                city_conflict=judged.c.city_conflict,
            )
        )
        result = await self._session.execute(statement)
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def exit_holders(self, keys: set[tuple[str, str]]) -> dict[tuple[str, str], str | None]:
        """For each (connector, ip) already on record, the proxy that last held it (None if unknown).

        The ingest asks this only for proxies whose last counted exit Redis does not know, to tell an exit counted
        before an upgrade or a Redis loss from a genuinely new one.
        """
        if not keys:
            return {}
        m = ConnectorExitIpModel
        asked = rows_of("asked", {"connector_id": m.connector_id, "ip": m.ip}, keys)
        query = select(m.connector_id, m.ip, m.proxy_id).join(
            asked, and_(m.connector_id == asked.c.connector_id, m.ip == asked.c.ip)
        )
        return {(row.connector_id, row.ip): row.proxy_id for row in (await self._session.execute(query)).all()}

    async def exit_summary(
        self, *, connector_ids: list[str] | None = None, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Per connector: distinct exits ever, distinct exits first seen in the window, reuse figures."""
        window = (
            func.sum(case((ConnectorExitIpModel.first_seen >= since, 1), else_=0))
            if since is not None
            else func.count(ConnectorExitIpModel.ip)
        )
        query = select(
            ConnectorExitIpModel.connector_id,
            func.count(ConnectorExitIpModel.ip).label("unique_total"),
            window.label("unique_in_window"),
            func.sum(ConnectorExitIpModel.sightings).label("sightings"),
            func.sum(case((ConnectorExitIpModel.sightings > 1, 1), else_=0)).label("reused"),
            func.max(ConnectorExitIpModel.sightings).label("max_sightings"),
            func.max(ConnectorExitIpModel.last_seen).label("last_seen"),
        ).group_by(ConnectorExitIpModel.connector_id)
        if connector_ids is not None:
            if not connector_ids:
                return []
            query = query.where(any_of(ConnectorExitIpModel.connector_id, connector_ids))
        result = await self._session.execute(query)
        return [
            {
                "connector_id": row.connector_id,
                "unique_total": int(row.unique_total or 0),
                "unique_in_window": int(row.unique_in_window or 0),
                "sightings": int(row.sightings or 0),
                "reused": int(row.reused or 0),
                "max_sightings": int(row.max_sightings or 0),
                "last_seen": row.last_seen,
            }
            for row in result.all()
        ]

    async def exit_sharing(self, *, connector_ids: list[str], since: datetime) -> dict[str, Any] | None:
        """How the exits ``connector_ids`` handed out since ``since`` overlap; None past ``READ_TIMEOUT_MS``.

        Per connector its distinct exits, how many were handed out more than once (ever) and how many another of the
        connectors also handed out in the window; per pair the exits both did; and the distinct exits across all.

        One read of the window: each IP folds into a bitmask of the connectors holding it (and of those that reused
        it), then the IPs are counted per pair of masks, a few rows that everything else is worked out from.
        """
        if not connector_ids:
            return {"exits": 0, "shared": 0, "connectors": [], "pairs": []}
        m = ConnectorExitIpModel
        # A connector's bit is its place in the list, bound once as one array parameter however often it is used.
        ids = array_of(m.connector_id, connector_ids)
        position = func.array_position(ids, m.connector_id, type_=Integer) - 1
        words = range((len(connector_ids) + _MASK_BITS - 1) // _MASK_BITS)

        def bit(word: int) -> Any:
            return case((position // _MASK_BITS == word, cast_sql(1, BigInteger).op("<<")(position % _MASK_BITS)), else_=0)

        per_ip = (
            select(
                *(func.bit_or(bit(word)).label(f"held_{word}") for word in words),
                *(func.bit_or(case((m.sightings > 1, bit(word)), else_=0)).label(f"reused_{word}") for word in words),
            )
            .where(m.connector_id == any_(ids), m.last_seen >= since)
            .group_by(m.ip)
            .subquery()
        )
        masks = [per_ip.c[f"{kind}_{word}"] for kind in ("held", "reused") for word in words]
        combinations = select(*masks, func.count().label("exits")).group_by(*masks)

        def members(row: Any, kind: str) -> list[str]:
            mask = sum(int(getattr(row, f"{kind}_{word}")) << (word * _MASK_BITS) for word in words)
            return [connector_id for place, connector_id in enumerate(connector_ids) if mask >> place & 1]

        async def read() -> dict[str, Any]:
            await self._session.execute(select(func.set_config("work_mem", _SHARING_WORK_MEM, True)))
            exits: Counter[str] = Counter()
            reused: Counter[str] = Counter()
            shared: Counter[str] = Counter()
            pairs: Counter[tuple[str, str]] = Counter()
            total = shared_total = 0
            for row in (await self._session.execute(combinations)).all():
                count, holders = int(row.exits), members(row, "held")
                total += count
                exits.update(dict.fromkeys(holders, count))
                reused.update(dict.fromkeys(members(row, "reused"), count))
                if len(holders) > 1:
                    shared_total += count
                    shared.update(dict.fromkeys(holders, count))
                    pairs.update(dict.fromkeys(itertools.combinations(sorted(holders), 2), count))
            return {
                "exits": total,
                "shared": shared_total,
                "connectors": [
                    {"connector_id": c, "exits": n, "reused": reused[c], "shared": shared[c]} for c, n in exits.items()
                ],
                "pairs": [{"connector_id": a, "other_id": b, "shared": n} for (a, b), n in pairs.items()],
            }

        return await self._time_limited(read)

    @staticmethod
    def _exit_ips_filtered(
        query: Any,
        *,
        connector_ids: list[str] | None = None,
        ip: str | None = None,
        proxy_id: str | None = None,
        country: str | None = None,
        claimed_country: str | None = None,
        verdict: str | None = None,
    ) -> Any:
        """The exit IPs view's filters, applied server side, each mirroring a column of the view but ``connector_ids``.

        Args:
            connector_ids: the connectors to show, one or a project's, or None for all (the caller answers an empty list itself).
        """
        m = ConnectorExitIpModel
        if connector_ids is not None:
            query = query.where(any_of(m.connector_id, connector_ids))
        if ip:
            query = query.where(m.ip == ip)
        if proxy_id:
            query = query.where(m.proxy_id == proxy_id)
        if country:
            query = query.where(m.country == country.upper())
        if claimed_country:
            query = query.where(m.claimed_country == claimed_country.upper())
        return query.where(*_verdict_clauses(m, verdict))

    async def exit_ips(self, *, limit: int = 100, offset: int = 0, **filters: Any) -> tuple[list[dict[str, Any]], int, bool]:
        """One page of distinct exit IPs, most recently seen first, how many match and whether that count is exact.

        Each row carries its latest state; ``filters`` are those of :meth:`_exit_ips_filtered`, and the count is taken
        as for observations (:meth:`_capped_total`).
        """
        if filters.get("connector_ids") == []:
            return [], 0, True
        m = ConnectorExitIpModel
        page = self._exit_ips_filtered(select(m), **filters).order_by(m.last_seen.desc(), m.connector_id, m.ip).offset(offset).limit(limit)
        found = (await self._session.execute(page)).scalars().all()
        total, exact = await self._capped_total(
            self._exit_ips_filtered(select(literal_column("1")).select_from(m), **filters), offset=offset, limit=limit, found=len(found)
        )
        rows = [
            {
                "connector_id": row.connector_id,
                "ip": row.ip,
                "first_seen": row.first_seen,
                "last_seen": row.last_seen,
                "sightings": row.sightings,
                "country": row.country,
                **{name: getattr(row, name) for name in self._LATEST_STATE},
            }
            for row in found
        ]
        return rows, total, exact

    async def count_exit_ips(self, **filters: Any) -> int | None:
        """The exact number of exit IPs under ``filters`` (see :meth:`_exact_total`)."""
        if filters.get("connector_ids") == []:
            return 0
        return await self._exact_total(self._exit_ips_filtered(select(literal_column("1")).select_from(ConnectorExitIpModel), **filters))

    async def delete_exit_ips_last_seen_before(self, cutoff: datetime) -> int:
        result = await self._session.execute(
            delete(ConnectorExitIpModel).where(ConnectorExitIpModel.last_seen < cutoff)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def estimated_count(self) -> int:
        """Rows in ``ip_observations`` as the planner last measured them.

        Free where ``count(*)`` reads the whole table and kept within a few percent by autovacuum; a table never
        analysed reports -1, so a new one is counted outright.
        """
        result = await self._session.execute(
            text("SELECT reltuples::bigint FROM pg_class WHERE oid = 'ip_observations'::regclass")
        )
        estimate = int(result.scalar() or 0)
        if estimate >= 0:
            return estimate
        result = await self._session.execute(text("SELECT count(*) FROM ip_observations"))
        return int(result.scalar() or 0)
