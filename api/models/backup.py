# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Pydantic models for the admin backup (export/import) feature.

The backup file is a small *unencrypted* JSON envelope whose ``ciphertext``
field holds a Fernet-encrypted, gzipped JSON ``payload``. Keeping the envelope
unencrypted lets the importer read version/compatibility metadata *before* the
passphrase is applied, so an incompatible file is rejected without ever
attempting decryption.

Entity rows are carried as plain dicts (full per-column dumps). The exact
column shape is guaranteed identical between source and target by the
``schema_version`` (Alembic head) compatibility gate, so generic dicts are both
safe and resilient to schema evolution - no per-column duplication that could
drift away from the SQLAlchemy models.
"""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

# Keys of the entity collections carried in a backup payload, in FK-safe
# insert order (users first, metrics last).
ENTITY_KEYS = (
    "users",
    "projects",
    "credentials",
    "connectors",
    "proxies",
    "proxy_metrics",
    "project_metrics",
    "provider_descriptors",
    "provider_audit_log",
    # IP attribution: configuration always, database files and history optionally.
    "geo_settings",
    "geo_databases",
    "geo_database_blobs",
    "ip_observations",
    "connector_exit_ips",
    # WireGuard: the install's key pair, then the devices (they reference projects).
    "wireguard_settings",
    "wireguard_peers",
)


class BackupKdf(BaseModel):
    """Key-derivation parameters needed to reproduce the encryption key."""

    algo: str = "pbkdf2-sha256"
    iterations: int
    salt: str  # base64


class BackupEnvelope(BaseModel):
    """Unencrypted outer wrapper of a backup file."""

    format: str
    format_version: int
    created_at: str
    app_version: str
    schema_version: str
    includes_metrics: bool
    # IP database files (tens to hundreds of megabytes each) travel only on request.
    includes_database_files: bool = False
    kdf: BackupKdf
    ciphertext: str  # base64 Fernet token of gzip(json(payload))


class BackupPayload(BaseModel):
    """Decrypted contents of a backup: one list of rows per entity."""

    users: list[dict[str, Any]] = Field(default_factory=list)
    auth_identities: list[dict[str, Any]] = Field(default_factory=list)
    api_tokens: list[dict[str, Any]] = Field(default_factory=list)
    auth_providers: list[dict[str, Any]] = Field(default_factory=list)
    projects: list[dict[str, Any]] = Field(default_factory=list)
    credentials: list[dict[str, Any]] = Field(default_factory=list)
    connectors: list[dict[str, Any]] = Field(default_factory=list)
    proxies: list[dict[str, Any]] = Field(default_factory=list)
    proxy_metrics: list[dict[str, Any]] = Field(default_factory=list)
    project_metrics: list[dict[str, Any]] = Field(default_factory=list)
    connector_metrics: list[dict[str, Any]] = Field(default_factory=list)
    host_metrics: list[dict[str, Any]] = Field(default_factory=list)
    tag_metrics: list[dict[str, Any]] = Field(default_factory=list)
    failure_metrics: list[dict[str, Any]] = Field(default_factory=list)
    alerts: list[dict[str, Any]] = Field(default_factory=list)
    provider_descriptors: list[dict[str, Any]] = Field(default_factory=list)
    geo_settings: list[dict[str, Any]] = Field(default_factory=list)
    geo_databases: list[dict[str, Any]] = Field(default_factory=list)
    geo_database_blobs: list[dict[str, Any]] = Field(default_factory=list)
    ip_observations: list[dict[str, Any]] = Field(default_factory=list)
    connector_exit_ips: list[dict[str, Any]] = Field(default_factory=list)
    exit_ip_reputation: list[dict[str, Any]] = Field(default_factory=list)
    connector_site_reputation: list[dict[str, Any]] = Field(default_factory=list)
    connector_factor_moves: list[dict[str, Any]] = Field(default_factory=list)
    exit_ip_avoid_moves: list[dict[str, Any]] = Field(default_factory=list)
    wireguard_settings: list[dict[str, Any]] = Field(default_factory=list)
    wireguard_peers: list[dict[str, Any]] = Field(default_factory=list)
    openvpn_settings: list[dict[str, Any]] = Field(default_factory=list)
    openvpn_peers: list[dict[str, Any]] = Field(default_factory=list)
    tunnel_peer_metrics: list[dict[str, Any]] = Field(default_factory=list)
    system_settings: list[dict[str, Any]] = Field(default_factory=list)
    audit_log: list[dict[str, Any]] = Field(default_factory=list)
    install_alerts: list[dict[str, Any]] = Field(default_factory=list)


class ExportRequest(BaseModel):
    """Request body for the export endpoint."""

    passphrase: str = Field(min_length=8)
    # History: proxy and project metrics, IP attribution observations and aggregates, exit reputation records, and
    # alerts.
    include_metrics: bool = False
    # The bytes of uploaded and downloaded IP databases. Their rows are always included.
    include_database_files: bool = False


@dataclass(frozen=True)
class BackupExport:
    """An exported backup file: its bytes, and the name it downloads as."""

    content: bytes
    filename: str


class UserConflict(BaseModel):
    """Describes how an imported user was altered to coexist with the kept user."""

    original_username: str
    new_username: str
    new_id: bool = False
    email_cleared: bool = False


class ImportSummary(BaseModel):
    """Counts of rows restored per entity, returned by the import endpoint.

    ``users`` counts imported rows only; the kept current user (if any) is not
    included. ``user_conflicts`` lists imported users that were renamed,
    re-identified or had their email cleared to avoid clashing with the kept
    user.
    """

    users: int = 0
    auth_identities: int = 0
    api_tokens: int = 0
    auth_providers: int = 0
    projects: int = 0
    credentials: int = 0
    connectors: int = 0
    proxies: int = 0
    proxy_metrics: int = 0
    project_metrics: int = 0
    connector_metrics: int = 0
    host_metrics: int = 0
    tag_metrics: int = 0
    failure_metrics: int = 0
    alerts: int = 0
    provider_descriptors: int = 0
    geo_settings: int = 0
    geo_databases: int = 0
    geo_database_blobs: int = 0
    ip_observations: int = 0
    connector_exit_ips: int = 0
    exit_ip_reputation: int = 0
    connector_site_reputation: int = 0
    connector_factor_moves: int = 0
    exit_ip_avoid_moves: int = 0
    wireguard_settings: int = 0
    wireguard_peers: int = 0
    openvpn_settings: int = 0
    openvpn_peers: int = 0
    tunnel_peer_metrics: int = 0
    # 1 when the backup's settings row was taken, or filled in the install's missing license key.
    system_settings: int = 0
    # The backup's entries added to the install's.
    audit_log: int = 0
    # The backup's resolved install alerts added to the install's.
    install_alerts: int = 0
    kept_current_user: bool = False
    user_conflicts: list[UserConflict] = Field(default_factory=list)
    # Cloud connectors the install had that the backup does not carry: moved to
    # projects named '<project> (deleting)', which go once their instances are terminated.
    deleting_cloud_connectors: int = 0
