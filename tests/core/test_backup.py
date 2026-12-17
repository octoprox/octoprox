# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The backup: the file's crypto and compatibility gate, the entities' rows, the kept user, the schema version, and the import.

Most tests are pure; those of the schema version and the import run on the test Postgres, and the Redis cleanup on the
test Redis.
"""

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.attention.alert import REOPEN_WINDOW, FoundAlert
from api.attention.checks import AttentionKind, Finding
from api.attention.install import InstallKind
from api.core.backup import (
    _ENTITY_SPECS,
    BACKUP_FORMAT_VERSION,
    BackupDecryptError,
    BackupError,
    BackupFile,
    BackupIncompatibleError,
    BackupRepository,
    ImportResult,
    _EntitySpec,
    _free,
    _KeptUser,
)
from api.core.stats import FailureKind, RequestCount
from api.db.alert_repository import AlertRepository
from api.db.audit_repository import AuditRepository, SystemSettingsRepository
from api.db.models import (
    AlertModel,
    ApiTokenModel,
    AuditLogModel,
    AuthIdentityModel,
    ConnectorFactorMoveModel,
    ConnectorSiteReputationModel,
    ExitIpAvoidMoveModel,
    ExitIpReputationModel,
    GeoDatabaseBlobModel,
    IpObservationModel,
    MetricFlushModel,
    MetricTotalsModel,
    ProxyMetricsModel,
    ProxyModel,
    UserModel,
)
from api.db.redis import (
    FAILURE_LOG_DATA_KEY,
    FAILURE_LOG_KEY,
    MITM_REQUESTS_KEY,
    RedisClient,
    project_keys,
)
from api.db.repository import (
    ConnectorRepository,
    CredentialRepository,
    ProjectRepository,
    ProxyRepository,
)
from api.db.reputation_repository import ExitReputationRepository
from api.models.alerts import AlertSettings
from api.models.attention import Severity
from api.models.audit import AuditEntry
from api.models.backup import BackupPayload, ImportSummary
from api.models.connector import Connector
from api.models.credential import Credential, CredentialType
from api.models.project import ExitReputationMode, Project
from api.models.proxy import Proxy, ProxyStatus
from api.providers.registry import build_registry
from api.reputation.record import ConnectorSiteKey, ExitIpKey, ReportCounts
from tests.conftest import HEAD

PASSPHRASE = "correct horse battery"
REGISTRY = build_registry(include_plugins=False)
SCHEMA = "019_add_entity_version_columns"


def _sample_payload() -> dict:
    return {
        "users": [{"id": "u1", "username": "admin"}],
        "projects": [{"id": "p1", "name": "Proj"}],
        "credentials": [],
        "connectors": [],
        "proxies": [],
        "proxy_metrics": [],
        "project_metrics": [],
        "host_metrics": [{"project_id": "p1", "connector_id": "c1", "host": "example.com", "request_count": 2}],
        "tag_metrics": [{"project_id": "p1", "connector_id": "c1", "tag": "eu", "request_count": 2}],
        "failure_metrics": [{"project_id": "p1", "kind": "upstream_timeout", "failure_count": 3}],
        "openvpn_settings": [{"id": "default", "ca_cert": "-----BEGIN CERTIFICATE-----"}],
        "openvpn_peers": [{"id": "o1", "project_id": "p1", "name": "laptop"}],
        "tunnel_peer_metrics": [{"peer_id": "o1", "project_id": "p1", "request_count": 1}],
        "geo_settings": [{"id": 1, "exit_ip_retention_days": 90}],
        "geo_databases": [{"id": "db1", "vendor": "maxmind", "kind": "country"}],
    }


def _built(**options: Any) -> BackupFile:
    """A file of the sample payload, as the export builds one."""
    return BackupFile.build(_sample_payload(), PASSPHRASE, schema_version=SCHEMA, include_metrics=False, **options)


class TestCryptoRoundTrip:
    def test_encrypt_decrypt_round_trip(self) -> None:
        payload = _sample_payload()
        backup = BackupFile.read(_built().content)
        envelope = backup.envelope
        assert envelope.schema_version == SCHEMA
        assert envelope.includes_metrics is False
        # Database files are opt-in; the flag defaults off and the payload
        # still carries the attribution configuration rows.
        assert envelope.includes_database_files is False

        out = backup.decrypt(PASSPHRASE)
        assert out.users == payload["users"]
        assert out.projects == payload["projects"]
        # A collection the payload model does not name would be dropped here, silently.
        assert out.host_metrics == payload["host_metrics"]
        assert out.tag_metrics == payload["tag_metrics"]
        assert out.failure_metrics == payload["failure_metrics"]
        assert out.openvpn_settings == payload["openvpn_settings"]
        assert out.openvpn_peers == payload["openvpn_peers"]
        assert out.tunnel_peer_metrics == payload["tunnel_peer_metrics"]
        assert out.geo_settings == payload["geo_settings"]
        assert out.geo_databases == payload["geo_databases"]
        assert out.geo_database_blobs == []

    def test_database_files_flag_recorded_in_envelope(self) -> None:
        assert BackupFile.read(_built(include_database_files=True).content).envelope.includes_database_files is True

    def test_wrong_passphrase_raises(self) -> None:
        with pytest.raises(BackupDecryptError):
            BackupFile.read(_built().content).decrypt("totally-wrong-passphrase")

    def test_garbage_file_rejected(self) -> None:
        with pytest.raises(BackupError):
            BackupFile.read(b"not a backup at all")

    def test_each_file_has_a_salt_of_its_own(self) -> None:
        """The key is derived per file: two exports under one passphrase share no key."""
        assert _built().envelope.kdf.salt != _built().envelope.kdf.salt


class TestEveryEntityTravels:
    def test_every_exported_entity_has_a_payload_and_a_summary_field(self) -> None:
        # Export writes every spec; import reads the payload model. A spec
        # the model does not name is exported and then dropped on import.
        keys = [spec.key for spec in _ENTITY_SPECS]
        assert [k for k in keys if k not in BackupPayload.model_fields] == []
        assert [k for k in keys if k not in ImportSummary.model_fields] == []

    def test_derived_state_stays_out_of_the_file(self) -> None:
        # Totals are recomputed from the imported history, and the flushes are the install's own bookkeeping.
        models = {spec.model for spec in _ENTITY_SPECS}
        assert MetricTotalsModel not in models and MetricFlushModel not in models

    def test_exit_reputation_records_are_history_restored_after_their_projects_and_connectors(self) -> None:
        """They ride the metrics flag like the exit IPs; the import's project delete takes those the file leaves out."""
        keys = [spec.key for spec in _ENTITY_SPECS]
        for model, key in (
            (ExitIpReputationModel, "exit_ip_reputation"),
            (ConnectorSiteReputationModel, "connector_site_reputation"),
            (ConnectorFactorMoveModel, "connector_factor_moves"),
            (ExitIpAvoidMoveModel, "exit_ip_avoid_moves"),
        ):
            [spec] = [spec for spec in _ENTITY_SPECS if spec.model is model]
            assert (spec.key, spec.is_metric) == (key, True)
            assert not spec.travels(include_metrics=False, include_database_files=True)
        assert keys.index("projects") < keys.index("exit_ip_reputation")
        assert keys.index("connectors") < keys.index("connector_site_reputation")
        assert keys.index("projects") < keys.index("connector_factor_moves")
        assert keys.index("projects") < keys.index("exit_ip_avoid_moves")


class TestCompatibility:
    @staticmethod
    def _file(**envelope: Any) -> BackupFile:
        """A built file read back, its envelope changed by ``envelope``."""
        changed = _built().envelope.model_copy(update=envelope)
        return BackupFile.read(changed.model_dump_json().encode("utf-8"))

    def test_matching_schema_passes(self) -> None:
        self._file().check_compatibility(SCHEMA)  # no raise

    def test_mismatched_schema_version_raises(self) -> None:
        with pytest.raises(BackupIncompatibleError):
            self._file().check_compatibility("001_initial_schema")

    def test_newer_format_version_raises(self) -> None:
        with pytest.raises(BackupIncompatibleError):
            self._file(format_version=BACKUP_FORMAT_VERSION + 1).check_compatibility(SCHEMA)

    def test_wrong_format_magic_raises(self) -> None:
        with pytest.raises(BackupIncompatibleError):
            self._file(format="something-else").check_compatibility(SCHEMA)


class TestColumnSerialization:
    def test_proxy_row_round_trip_preserves_fields(self) -> None:
        created = datetime(2026, 1, 1, 12, 0, 0)
        proxy = ProxyModel(
            id="proxy-1",
            host="proxy.example.com",
            port=8080,
            protocol="http",
            connector_id="conn-1",
            tags=["a", "b"],
            metadata_={"region": "eu"},
            created_at=created,
            updated_at=datetime(2026, 1, 2, 0, 0, 0),
        )
        spec = _EntitySpec("proxies", ProxyModel)
        row = spec.dump(proxy)
        # Datetimes are serialized to ISO strings; the metadata_ attribute
        # (DB column "metadata") is dumped under its ORM attribute name.
        assert row["created_at"] == "2026-01-01T12:00:00"
        assert row["metadata_"] == {"region": "eu"}

        rebuilt = spec.build(row)
        assert rebuilt.host == "proxy.example.com"
        assert rebuilt.port == 8080
        assert rebuilt.tags == ["a", "b"]
        assert rebuilt.metadata_ == {"region": "eu"}
        assert rebuilt.created_at == created

    def test_a_service_account_keeps_its_kind(self) -> None:
        spec = _EntitySpec("users", UserModel)
        row = spec.dump(UserModel(id="u-bot", username="bot", email="", role="viewer", kind="service"))

        assert row["kind"] == "service"
        assert spec.build(row).kind == "service"

    def test_a_key_the_model_does_not_map_is_skipped(self) -> None:
        rebuilt = _EntitySpec("proxies", ProxyModel).build({"id": "proxy-1", "host": "h.example.com", "retired": 1})
        assert rebuilt.host == "h.example.com" and not hasattr(rebuilt, "retired")

    def test_metric_id_dropped_on_import(self) -> None:
        spec = _EntitySpec(
            "proxy_metrics", ProxyMetricsModel, is_metric=True, preserve_id=False
        )
        rebuilt = spec.build({"id": 999, "proxy_id": "proxy-1", "request_count": 5})
        # The auto-increment id must not be carried over (it would clash with
        # the sequence); the sequence assigns a fresh one on flush.
        assert rebuilt.id is None
        assert rebuilt.proxy_id == "proxy-1"
        assert rebuilt.request_count == 5

    def test_database_blob_round_trips_as_base64(self) -> None:
        # An mmdb file is binary and not JSON-safe; it travels base64-encoded
        # and comes back as the same bytes.
        content = bytes(range(256)) * 3
        blob = GeoDatabaseBlobModel(database_id="db1", data=content)
        spec = _EntitySpec("geo_database_blobs", GeoDatabaseBlobModel, is_database_file=True)
        row = spec.dump(blob)
        assert isinstance(row["data"], str)

        rebuilt = spec.build(row)
        assert rebuilt.data == content
        assert rebuilt.database_id == "db1"

    def test_observation_id_dropped_on_import(self) -> None:
        spec = _EntitySpec("ip_observations", IpObservationModel, is_metric=True, preserve_id=False)
        rebuilt = spec.build({"id": 42, "ip": "1.2.3.4", "source": "health_check", "observed_at": "2026-01-01T12:00:00"})
        assert rebuilt.id is None
        assert rebuilt.ip == "1.2.3.4"
        assert rebuilt.observed_at == datetime(2026, 1, 1, 12, 0, 0)


class TestUserConflictResolution:
    KEPT = _KeptUser(id="kept-id", username="admin", email="admin@example.com")

    def test_no_conflict_leaves_rows_untouched(self) -> None:
        rows = [{"id": "u2", "username": "bob", "email": "bob@example.com"}]
        assert self.KEPT.resolve_conflicts(rows, {}) == []
        assert rows == [{"id": "u2", "username": "bob", "email": "bob@example.com"}]

    def test_same_id_gets_fresh_id(self) -> None:
        rows = [{"id": "kept-id", "username": "other", "email": ""}]
        id_map: dict[str, str] = {}
        conflicts = self.KEPT.resolve_conflicts(rows, id_map)
        assert rows[0]["id"] != "kept-id"
        assert len(rows[0]["id"]) == 36  # uuid4
        # The imported sign-ins and tokens of that user follow it to the fresh id.
        assert id_map == {"kept-id": rows[0]["id"]}
        assert conflicts[0].new_id is True
        assert conflicts[0].new_username == "other"

    def test_same_username_is_renamed(self) -> None:
        rows = [{"id": "u2", "username": "admin", "email": ""}]
        conflicts = self.KEPT.resolve_conflicts(rows, {})
        assert rows[0]["username"] == "admin-imported"
        assert conflicts == [
            conflicts[0].model_copy(
                update={"original_username": "admin", "new_username": "admin-imported"}
            )
        ]

    def test_rename_avoids_other_imported_usernames(self) -> None:
        rows = [
            {"id": "u2", "username": "admin", "email": ""},
            {"id": "u3", "username": "admin-imported", "email": ""},
            {"id": "u4", "username": "admin-imported-2", "email": ""},
        ]
        self.KEPT.resolve_conflicts(rows, {})
        assert rows[0]["username"] == "admin-imported-3"
        usernames = [r["username"] for r in rows]
        assert len(set(usernames)) == 3

    def test_same_email_is_cleared(self) -> None:
        rows = [{"id": "u2", "username": "other", "email": "admin@example.com"}]
        conflicts = self.KEPT.resolve_conflicts(rows, {})
        assert rows[0]["email"] == ""
        assert conflicts[0].email_cleared is True

    def test_empty_kept_email_never_conflicts(self) -> None:
        kept = replace(self.KEPT, email="")
        rows = [{"id": "u2", "username": "other", "email": ""}]
        assert kept.resolve_conflicts(rows, {}) == []

    def test_all_three_conflicts_reported_once(self) -> None:
        rows = [{"id": "kept-id", "username": "admin", "email": "admin@example.com"}]
        conflicts = self.KEPT.resolve_conflicts(rows, {})
        assert len(conflicts) == 1
        c = conflicts[0]
        assert (c.new_id, c.new_username, c.email_cleared) == (
            True,
            "admin-imported",
            True,
        )


class TestForgetProjects:
    def test_a_projects_keys_are_its_captures_and_failure_log(self) -> None:
        keys = project_keys("p1")
        assert len(keys) == len(set(keys)) == 1 + 2 * len(FailureKind)
        assert all(":p1:" in key or key.endswith(":p1") for key in keys)
        assert MITM_REQUESTS_KEY.format(project_id="p1") in keys
        assert FAILURE_LOG_KEY.format(project_id="p1", kind="upstream_timeout") in keys
        assert FAILURE_LOG_DATA_KEY.format(project_id="p1", kind="upstream_timeout") in keys

    async def test_deletes_only_the_removed_projects_keys_in_batches(self, redis_client: RedisClient) -> None:
        # Enough projects that their key names fill more than one DEL.
        removed = [f"gone-{n}" for n in range(80)]
        for project_id in [*removed, "kept"]:
            await redis_client.client.xadd(MITM_REQUESTS_KEY.format(project_id=project_id), {"method": "GET"})
            examples = FAILURE_LOG_DATA_KEY.format(project_id=project_id, kind="upstream_timeout")
            await redis_client.client.hset(examples, "f1", "{}")

        result = ImportResult(ImportSummary(), removed_project_ids=removed)
        assert await result.forget_removed_projects(redis_client) == 2 * len(removed)
        assert await redis_client.client.exists(MITM_REQUESTS_KEY.format(project_id="gone-7")) == 0
        assert await redis_client.client.exists(
            MITM_REQUESTS_KEY.format(project_id="kept"),
            FAILURE_LOG_DATA_KEY.format(project_id="kept", kind="upstream_timeout"),
        ) == 2
        assert await ImportResult(ImportSummary()).forget_removed_projects(redis_client) == 0


class TestOnTheDatabase:
    async def test_the_schema_version_is_the_revision_the_database_records(self, db_session: AsyncSession) -> None:
        """A 5.x file carries 047 and is refused; a 6.0 file carries 6.0's revision."""
        assert await BackupRepository(db_session).schema_version() == HEAD

    async def test_a_database_without_a_version_table_has_no_schema_version(
        self, db_session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Read as Alembic reads it: no table is no revision, so the file is refused rather than the query failing."""
        async with db_session_factory() as session:
            # Hidden in this transaction only: the rollback brings it back.
            await session.execute(text("ALTER TABLE alembic_version RENAME TO hidden_version_table"))
            with pytest.raises(BackupError, match="no applied migration revision"):
                await BackupRepository(session).schema_version()
            await session.rollback()

    async def test_a_file_exported_here_imports_here(self, db_session: AsyncSession) -> None:
        await ProjectRepository(db_session).create(Project(name="Kept", username="kept", password="pw"))
        await db_session.commit()
        repository = BackupRepository(db_session)
        payload = await repository.export(include_metrics=True)
        built = BackupFile.build(
            payload, PASSPHRASE, schema_version=await repository.schema_version(), include_metrics=True
        )

        backup = BackupFile.read(built.content)
        backup.check_compatibility(await repository.schema_version())
        result = await repository.replace_all(backup.decrypt(PASSPHRASE), REGISTRY)
        await db_session.commit()

        assert set(payload) == {spec.key for spec in _ENTITY_SPECS}
        assert result.summary.projects == 1
        assert [project.name for project in await ProjectRepository(db_session).get_all()] == ["Kept"]

    async def test_exit_reputation_records_travel_with_the_history_and_come_back_as_they_were(
        self, db_session: AsyncSession
    ) -> None:
        """Their days travel as ISO dates, as their times do."""
        project = await ProjectRepository(db_session).create(
            Project(name="Rep", username="rep", password="pw", exit_reputation=ExitReputationMode.AVOID)
        )
        credential = Credential(name="Rep", type=CredentialType.STATIC_PROXY_PROVIDER, project_id=project.id, config={})
        await CredentialRepository(db_session).create(credential)
        connector = Connector(
            name="Rep", credential_id=credential.id, credential_type=CredentialType.STATIC_PROXY_PROVIDER,
            project_id=project.id, config={},
        )
        await ConnectorRepository(db_session).create(connector)
        ip_key = ExitIpKey(project.id, "203.0.113.7", "google.com")
        connector_key = ConnectorSiteKey(project.id, connector.id, "google.com", "US")
        records = ExitReputationRepository(db_session)
        await records.apply_reports({ip_key: ReportCounts(bad=2, reason="captcha")}, datetime(2026, 11, 14, 12))
        await records.apply_evidence(
            {connector_key: RequestCount(requests=50, blocked=2)},
            [connector.id],
            datetime(2026, 11, 14, 12),
            timedelta(minutes=1),
        )
        await db_session.commit()
        moves = await records.factor_moves(project.id, "google.com", ["US"], [connector.id], datetime(2026, 11, 14))
        avoids = await records.avoid_moves(project.id, "google.com", ["203.0.113.7"], datetime(2026, 11, 14))
        before = (await records.ip_record(ip_key), await records.connector_record(connector_key))
        repository = BackupRepository(db_session)

        exported = await repository.export(include_metrics=False)
        assert exported["exit_ip_reputation"] == exported["connector_site_reputation"] == []
        assert exported["connector_factor_moves"] == exported["exit_ip_avoid_moves"] == []
        payload = await repository.export(include_metrics=True)
        assert payload["connector_site_reputation"][0]["last_seen_day"] == "2026-11-14"
        assert payload["connector_factor_moves"][0]["at"] == "2026-11-14T12:00:00"
        assert payload["exit_ip_avoid_moves"][0]["new_avoid_until"] == "2026-11-14T13:00:00"
        result = await repository.replace_all(BackupPayload.model_validate(payload), REGISTRY)
        await db_session.commit()

        assert (result.summary.exit_ip_reputation, result.summary.connector_site_reputation) == (1, 1)
        assert (result.summary.connector_factor_moves, result.summary.exit_ip_avoid_moves) == (1, 1)
        assert None not in before
        assert (await records.ip_record(ip_key), await records.connector_record(connector_key)) == before
        # The dynamic connector's move from not judged to its factor, as it was.
        assert [(move.old_factor, move.new_factor, move.requests, move.blocked_reports) for move in moves] == [
            (None, 0.95, 50, 2)
        ]
        assert await records.factor_moves(project.id, "google.com", ["US"], [connector.id], datetime(2026, 11, 14)) == moves
        # The exit IP's avoid begun by the reports, as it was.
        assert [(move.at, move.old_avoid_until, move.new_avoid_until) for move in avoids] == [
            (datetime(2026, 11, 14, 12), None, datetime(2026, 11, 14, 13))
        ]
        assert await records.avoid_moves(project.id, "google.com", ["203.0.113.7"], datetime(2026, 11, 14)) == avoids

    async def test_the_kept_user_keeps_its_sign_ins_and_tokens_and_its_imported_copy_takes_its_own(
        self, db_session: AsyncSession
    ) -> None:
        """The file's copy of the kept user gets a fresh id its sign-ins and tokens follow; any that is the kept one's is dropped."""
        db_session.add(UserModel(id="kept-user", username="kept", email="kept@example.com"))
        await db_session.flush()
        db_session.add(AuthIdentityModel(id="ki", user_id="kept-user", provider="github", subject="kept-gh"))
        db_session.add(ApiTokenModel(id="kt", user_id="kept-user", name="k", token_hash="hash-kept", token_prefix="p"))
        await db_session.commit()
        payload = BackupPayload(
            users=[
                {"id": "kept-user", "username": "kept", "email": "kept@example.com"},
                {"id": "other", "username": "other", "email": ""},
            ],
            auth_identities=[
                {"id": "i-follows", "user_id": "kept-user", "provider": "google", "subject": "copy-google"},
                {"id": "i-taken", "user_id": "other", "provider": "github", "subject": "kept-gh"},
            ],
            api_tokens=[
                {"id": "t-follows", "user_id": "kept-user", "name": "c", "token_hash": "hash-copy", "token_prefix": "p"},
                {"id": "t-taken", "user_id": "other", "name": "o", "token_hash": "hash-kept", "token_prefix": "p"},
            ],
        )

        result = await BackupRepository(db_session).replace_all(payload, REGISTRY, keep_user_id="kept-user")
        await db_session.commit()

        copy = (await db_session.execute(select(UserModel.id).where(UserModel.username == "kept-imported"))).scalar_one()
        identities = {
            row.id: row.user_id for row in await db_session.execute(select(AuthIdentityModel.id, AuthIdentityModel.user_id))
        }
        tokens = {row.id: row.user_id for row in await db_session.execute(select(ApiTokenModel.id, ApiTokenModel.user_id))}
        assert copy != "kept-user"
        assert identities == {"ki": "kept-user", "i-follows": copy}
        assert tokens == {"kt": "kept-user", "t-follows": copy}
        assert [conflict.original_username for conflict in result.summary.user_conflicts] == ["kept"]

    async def test_an_app_connection_stays_with_the_install_that_granted_it(self, db_session: AsyncSession) -> None:
        """It is bound to this install's public URL and key; its app signs in to the other install again."""
        db_session.add(UserModel(id="u1", username="alice"))
        await db_session.flush()
        db_session.add_all(
            [
                ApiTokenModel(id="made", user_id="u1", name="ci", token_hash="h1", token_prefix="p", mcp_only=True),
                ApiTokenModel(
                    id="app", user_id="u1", name="Tool", token_hash="h2", token_prefix="p", mcp_only=True,
                    oauth_client_id="https://app.example.com/client", refresh_token_hash="r",
                ),
            ]
        )
        await db_session.commit()

        payload = await BackupRepository(db_session).export(include_metrics=False)

        assert [(row["id"], row["mcp_only"]) for row in payload["api_tokens"]] == [("made", True)]


class TestTheInstallsOwnRowsStay:
    """An import keeps the install's audit trail and settings, and adds the backup's to them."""

    @staticmethod
    def _entry(entry_id: str, name: str) -> AuditEntry:
        return AuditEntry(
            id=entry_id, created_at=datetime(2026, 11, 1), action="updated", entity_type="connector", entity_name=name
        )

    async def test_the_trail_keeps_its_entries_and_gains_the_backups_new_ones(self, db_session: AsyncSession) -> None:
        await AuditRepository(db_session).add([self._entry("kept", "install"), self._entry("both", "install")])
        await db_session.commit()
        # As an export dumps a row: the backup's copy of "both" says otherwise, and "new" is the install's to gain.
        row = {
            "id": "new", "created_at": "2026-10-01T00:00:00", "action": "created", "entity_type": "proxy",
            "entity_id": "x1", "entity_name": "backup", "project_id": None, "actor_id": None, "actor": "",
            "request_id": None, "changes": {"host": [None, "h"]}, "details": {},
        }

        result = await BackupRepository(db_session).replace_all(
            BackupPayload(audit_log=[{**row, "id": "both"}, row]), REGISTRY
        )
        await db_session.commit()

        names = dict((await db_session.execute(select(AuditLogModel.id, AuditLogModel.entity_name))).all())
        assert names == {"kept": "install", "both": "install", "new": "backup"}
        assert result.summary.audit_log == 1

    @pytest.mark.parametrize(
        ("install", "backup", "kept", "taken"),
        [
            (None, (30, "oxl1.backup"), (30, "oxl1.backup"), 1),
            ((90, None), (30, "oxl1.backup"), (90, "oxl1.backup"), 1),
            ((90, "oxl1.install"), (30, "oxl1.backup"), (90, "oxl1.install"), 0),
            ((90, None), (30, None), (90, None), 0),
            ((90, "oxl1.install"), None, (90, "oxl1.install"), 0),
        ],
        ids=["no-row", "fills-the-key", "keeps-the-key", "nothing-to-fill", "no-backup-row"],
    )
    async def test_the_settings_stay_and_a_missing_license_key_is_filled_in(
        self,
        db_session: AsyncSession,
        install: tuple[int, str | None] | None,
        backup: tuple[int, str | None] | None,
        kept: tuple[int, str | None],
        taken: int,
    ) -> None:
        settings = SystemSettingsRepository(db_session)
        if install is not None:
            await settings.set_audit_retention(install[0])
            await settings.set_license_key(install[1])
            await db_session.commit()
        rows = []
        if backup is not None:
            rows = [{"id": 1, "audit_retention_days": backup[0], "license_key": backup[1]}]

        result = await BackupRepository(db_session).replace_all(BackupPayload(system_settings=rows), REGISTRY)
        await db_session.commit()

        stored = await settings.get()
        assert (stored.audit_retention_days, stored.license_key) == kept
        assert result.summary.system_settings == taken

    async def test_an_export_carries_both(self, db_session: AsyncSession) -> None:
        await AuditRepository(db_session).add([self._entry("e1", "install")])
        await SystemSettingsRepository(db_session).set_audit_retention(30)
        await db_session.commit()

        payload = await BackupRepository(db_session).export(include_metrics=False)

        assert [row["id"] for row in payload["audit_log"]] == ["e1"]
        assert [(row["id"], row["audit_retention_days"]) for row in payload["system_settings"]] == [(1, 30)]
        assert BackupPayload.model_validate(payload).audit_log[0]["entity_name"] == "install"


class TestAlerts:
    """A project's alerts are history that goes and comes with its project; the install's resolved ones join this
    install's, as its audit trail does, and never an open one."""

    @staticmethod
    def _finding(key: str) -> Finding:
        return Finding(
            key=key, kind=AttentionKind.CONNECTORS_OFF if key == "connectors_off" else InstallKind(key),
            severity=Severity.PROBLEM, lead="", subject="", text=" text.", link="connectors", action="",
        )

    @classmethod
    async def _run(
        cls, session: AsyncSession, at: datetime, found: dict[str, list[str]], checked: list[str]
    ) -> None:
        """What an alerts run at ``at`` stores: ``found`` maps each scope ('' for the install) to its keys."""
        rows = [FoundAlert(scope, cls._finding(key)) for scope, keys in found.items() for key in keys]
        await AlertRepository(session).reconcile(rows, checked, [], at, reopen=REOPEN_WINDOW)
        await session.commit()

    @staticmethod
    async def _stored(session: AsyncSession) -> set[tuple[str | None, str, bool]]:
        rows = (await session.execute(select(AlertModel))).scalars()
        return {(row.project_id, row.key, row.resolved_at is None) for row in rows}

    async def test_project_alerts_and_resolved_install_alerts_travel_with_the_history(
        self, db_session: AsyncSession
    ) -> None:
        project = await ProjectRepository(db_session).create(Project(name="Alerted", username="alerted", password="pw"))
        await ProjectRepository(db_session).write_alert_settings(project.id, AlertSettings(vendor_min=20, keep_days=0))
        await db_session.commit()
        t0 = datetime(2026, 11, 18, 9)
        await self._run(db_session, t0, {project.id: ["connectors_off"], "": ["ip_databases", "background_behind"]}, [])
        await self._run(db_session, t0 + timedelta(minutes=1), {project.id: ["connectors_off"], "": ["ip_databases"]}, [""])
        repository = BackupRepository(db_session)

        exported = await repository.export(include_metrics=False)
        assert (exported["alerts"], exported["install_alerts"]) == ([], [])
        assert exported["projects"][0]["alert_settings"] == {"vendor_min": 20, "keep_days": 0}
        payload = await repository.export(include_metrics=True)
        assert [row["key"] for row in payload["alerts"]] == ["connectors_off"]
        # The open install alert stays behind.
        assert [row["key"] for row in payload["install_alerts"]] == ["background_behind"]

        # Meanwhile this install had its own history, and an open alert of the same key.
        await db_session.execute(delete(AlertModel))
        await db_session.commit()
        await self._run(db_session, t0 + timedelta(hours=1), {"": ["no_gateway_serving", "background_behind"]}, [])
        await self._run(db_session, t0 + timedelta(hours=1, minutes=1), {"": ["background_behind"]}, [""])
        result = await repository.replace_all(BackupPayload.model_validate(payload), REGISTRY)
        await db_session.commit()

        assert (result.summary.alerts, result.summary.install_alerts) == (1, 1)
        assert await self._stored(db_session) == {
            (project.id, "connectors_off", True),
            (None, "no_gateway_serving", False),
            (None, "background_behind", True),
            (None, "background_behind", False),
        }
        restored = await ProjectRepository(db_session).alert_settings([project.id])
        assert restored[project.id] == AlertSettings(vendor_min=20, keep_days=0)

        # Imported again: the install's history already holds the backup's.
        again = await repository.replace_all(BackupPayload.model_validate(payload), REGISTRY)
        assert again.summary.install_alerts == 0

    async def test_an_older_backup_without_them_imports(self, db_session: AsyncSession) -> None:
        await ProjectRepository(db_session).create(Project(name="Old", username="old", password="pw"))
        await db_session.commit()
        payload = await BackupRepository(db_session).export(include_metrics=True)
        for row in payload["projects"]:
            del row["alert_settings"]
        del payload["alerts"], payload["install_alerts"]

        result = await BackupRepository(db_session).replace_all(BackupPayload.model_validate(payload), REGISTRY)
        await db_session.commit()

        assert (result.summary.projects, result.summary.alerts, result.summary.install_alerts) == (1, 0, 0)
        [project] = await ProjectRepository(db_session).get_all()
        assert await ProjectRepository(db_session).alert_settings([project.id]) == {project.id: AlertSettings()}


class TestCloudConnectorsLeaving:
    """A cloud connector the backup does not carry goes through the connector delete, from a project of its own."""

    async def _project(self, db_session: AsyncSession, name: str = "Current") -> Project:
        project = Project(name=name, username=name.lower(), password="pw")
        await ProjectRepository(db_session).create(project)
        return project

    async def _connector(self, db_session: AsyncSession, project: Project, type_: str = "aws") -> Connector:
        credential = Credential(name=f"{type_}-{uuid4().hex[:6]}", type=type_, project_id=project.id, config={"k": "v"})
        connector = Connector(
            name=credential.name, credential_id=credential.id, credential_type=type_, project_id=project.id
        )
        await CredentialRepository(db_session).create(credential)
        await ConnectorRepository(db_session).create(connector)
        return connector

    async def test_one_of_a_removed_project_is_moved_to_a_deleting_project_and_marked_as_a_delete_marks_it(
        self, db_session: AsyncSession
    ) -> None:
        project = await self._project(db_session)
        cloud = await self._connector(db_session, project)
        static = await self._connector(db_session, project, "static_proxy_provider")
        instance = Proxy(host="10.0.0.1", port=3128, connector_id=cloud.id, status=ProxyStatus.HEALTHY)
        await ProxyRepository(db_session).create(instance)
        await db_session.commit()

        result = await BackupRepository(db_session).replace_all(BackupPayload(), REGISTRY)
        await db_session.commit()

        assert result.deleting_connector_ids == [cloud.id]
        assert result.summary.deleting_cloud_connectors == 1
        [holder] = await ProjectRepository(db_session).get_all()
        assert (holder.name, holder.username, holder.pending_deletion) == ("Current (deleting)", "current-deleting", True)
        moved = await ConnectorRepository(db_session).get_by_id(cloud.id)
        assert moved is not None
        assert (moved.project_id, moved.enabled, moved.pending_deletion) == (holder.id, False, True)
        [copy] = await CredentialRepository(db_session).get_by_project(holder.id)
        assert (copy.id, copy.type, copy.config) == (moved.credential_id, "aws", {"k": "v"})
        assert copy.id != cloud.credential_id
        assert [proxy.status for proxy in await ProxyRepository(db_session).get_by_connector(cloud.id)] == [
            ProxyStatus.TERMINATING
        ]
        assert await ConnectorRepository(db_session).get_by_id(static.id) is None

    async def test_one_the_backup_leaves_out_of_a_project_it_restores_moves_out_while_a_carried_one_stays(
        self, db_session: AsyncSession
    ) -> None:
        project = await self._project(db_session)
        carried = await self._connector(db_session, project)
        await db_session.commit()
        repository = BackupRepository(db_session)
        payload = BackupPayload.model_validate(await repository.export(include_metrics=False))
        added = await self._connector(db_session, project)
        await db_session.commit()

        result = await repository.replace_all(payload, REGISTRY)
        await db_session.commit()

        assert result.deleting_connector_ids == [added.id]
        restored = await ProjectRepository(db_session).get_by_id(project.id)
        assert restored is not None and not restored.pending_deletion
        stays = await ConnectorRepository(db_session).get_by_id(carried.id)
        assert stays is not None and (stays.project_id, stays.pending_deletion) == (project.id, False)
        moved = await ConnectorRepository(db_session).get_by_id(added.id)
        assert moved is not None and moved.project_id != project.id and moved.pending_deletion

    async def test_a_name_or_username_a_project_still_here_has_gets_a_number(self, db_session: AsyncSession) -> None:
        """Holders are made before the wipe: an earlier import's holder still here takes the plain name."""
        project = await self._project(db_session)
        cloud = await self._connector(db_session, project)
        earlier = Project(name="Current (deleting)", username="current-deleting", password="pw")
        await ProjectRepository(db_session).create(earlier)
        await db_session.commit()

        result = await BackupRepository(db_session).replace_all(BackupPayload(), REGISTRY)
        await db_session.commit()

        assert result.deleting_connector_ids == [cloud.id]
        [holder] = await ProjectRepository(db_session).get_all()
        assert (holder.name, holder.username) == ("Current (deleting) 2", "current-deleting2")

    def test_a_name_or_username_the_backup_carries_gets_the_first_free_number(self) -> None:
        names = {"Current (deleting)", "Current (deleting) 2"}
        assert _free("Current", " (deleting)", names, separator=" ") == "Current (deleting) 3"
        assert _free("current", "-deleting", {"current-deleting"}, separator="") == "current-deleting2"
        assert _free("Other", " (deleting)", names, separator=" ") == "Other (deleting)"

    def test_a_long_name_is_cut_short_so_the_holder_fits_the_column(self) -> None:
        long = "x" * 255
        first = _free(long, " (deleting)", set(), separator=" ")
        assert len(first) == 255 and first.endswith("x (deleting)")
        second = _free(long, " (deleting)", {first}, separator=" ")
        assert len(second) == 255 and second.endswith("x (deleting) 2")
