# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Persistence for sign-in providers, linked identities and API tokens."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.core import utc_now
from api.db.filters import any_of
from api.db.models import (
    ApiTokenModel,
    AuthIdentityModel,
    AuthProviderModel,
    OAuthClientModel,
    UserModel,
)
from api.db.repository import UserRepository
from api.models.auth import ApiToken, AuthIdentity, AuthProviderConfig, AuthProviderKind, TokenUsage
from api.models.oauth import OAuthClient
from api.models.user import User


class AuthProviderRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_all(self) -> dict[AuthProviderKind, AuthProviderConfig]:
        """Every stored provider by kind. Kinds never saved are absent."""
        result = await self._session.execute(select(AuthProviderModel))
        return {AuthProviderKind(m.kind): self._to_domain(m) for m in result.scalars().all()}

    async def get(self, kind: AuthProviderKind) -> AuthProviderConfig | None:
        model = await self._session.get(AuthProviderModel, kind.value)
        return self._to_domain(model) if model else None

    async def get_enabled(self) -> list[AuthProviderConfig]:
        result = await self._session.execute(
            select(AuthProviderModel).where(AuthProviderModel.enabled.is_(True)).order_by(AuthProviderModel.kind)
        )
        return [self._to_domain(m) for m in result.scalars().all()]

    async def save(self, config: AuthProviderConfig) -> AuthProviderConfig:
        model = await self._session.get(AuthProviderModel, config.kind.value)
        if model is None:
            model = AuthProviderModel(kind=config.kind.value)
            self._session.add(model)
        model.enabled = config.enabled
        model.client_id = config.client_id
        model.client_secret = config.client_secret
        model.tenant_id = config.tenant_id
        model.updated_by = config.updated_by
        model.updated_at = utc_now()
        await self._session.flush()
        return self._to_domain(model)

    @staticmethod
    def _to_domain(model: AuthProviderModel) -> AuthProviderConfig:
        return AuthProviderConfig(
            kind=AuthProviderKind(model.kind),
            enabled=model.enabled,
            client_id=model.client_id,
            client_secret=model.client_secret,
            tenant_id=model.tenant_id,
            updated_by=model.updated_by,
            updated_at=model.updated_at,
        )


class AuthIdentityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_subject(self, provider: AuthProviderKind, subject: str) -> AuthIdentity | None:
        result = await self._session.execute(
            select(AuthIdentityModel).where(
                AuthIdentityModel.provider == provider.value, AuthIdentityModel.subject == subject
            )
        )
        model = result.scalar_one_or_none()
        return self._to_domain(model) if model else None

    async def get_for_user(self, user_id: str, provider: AuthProviderKind) -> AuthIdentity | None:
        result = await self._session.execute(
            select(AuthIdentityModel).where(
                AuthIdentityModel.user_id == user_id, AuthIdentityModel.provider == provider.value
            )
        )
        model = result.scalar_one_or_none()
        return self._to_domain(model) if model else None

    async def list_for_user(self, user_id: str) -> list[AuthIdentity]:
        result = await self._session.execute(
            select(AuthIdentityModel)
            .where(AuthIdentityModel.user_id == user_id)
            .order_by(AuthIdentityModel.created_at)
        )
        return [self._to_domain(m) for m in result.scalars().all()]

    async def providers_by_user(self) -> dict[str, list[str]]:
        """Provider kinds linked to each user, for the user list in one query."""
        result = await self._session.execute(
            select(AuthIdentityModel.user_id, AuthIdentityModel.provider).order_by(AuthIdentityModel.created_at)
        )
        by_user: dict[str, list[str]] = {}
        for user_id, provider in result.all():
            by_user.setdefault(user_id, []).append(provider)
        return by_user

    async def create(self, identity: AuthIdentity) -> AuthIdentity:
        self._session.add(
            AuthIdentityModel(
                id=identity.id,
                user_id=identity.user_id,
                provider=identity.provider.value,
                subject=identity.subject,
                email=identity.email,
                created_at=identity.created_at,
                last_login_at=identity.last_login_at,
            )
        )
        await self._session.flush()
        return identity

    async def touch_last_login(self, identity_id: str, email: str) -> None:
        """Stamp the login and refresh the display email to what the provider now reports."""
        await self._session.execute(
            update(AuthIdentityModel)
            .where(AuthIdentityModel.id == identity_id)
            .values(last_login_at=utc_now(), email=email)
        )

    async def delete(self, user_id: str, identity_id: str) -> AuthIdentity | None:
        """Unlink one of a user's identities; the identity as it was, or None when the user has no such identity."""
        result = await self._session.execute(
            delete(AuthIdentityModel)
            .where(AuthIdentityModel.id == identity_id, AuthIdentityModel.user_id == user_id)
            .returning(AuthIdentityModel)
        )
        model = result.scalar_one_or_none()
        return self._to_domain(model) if model else None

    @staticmethod
    def _to_domain(model: AuthIdentityModel) -> AuthIdentity:
        return AuthIdentity(
            id=model.id,
            user_id=model.user_id,
            provider=AuthProviderKind(model.provider),
            subject=model.subject,
            email=model.email,
            created_at=model.created_at,
            last_login_at=model.last_login_at,
        )


class ApiTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_with_user(self, token_hash: str) -> tuple[ApiToken, User] | None:
        """The token with this hash and its user, joined in one statement; None when no token has it."""
        result = await self._session.execute(
            select(ApiTokenModel, UserModel)
            .join(UserModel, UserModel.id == ApiTokenModel.user_id)
            .where(ApiTokenModel.token_hash == token_hash)
        )
        row = result.one_or_none()
        if row is None:
            return None
        token, user = row
        return self._to_domain(token), UserRepository(self._session)._to_domain(user)

    async def list_for_user(self, user_id: str) -> list[ApiToken]:
        result = await self._session.execute(
            select(ApiTokenModel).where(ApiTokenModel.user_id == user_id).order_by(ApiTokenModel.created_at)
        )
        return [self._to_domain(m) for m in result.scalars().all()]

    async def usage_by_user(self, user_ids: Iterable[str] | None = None) -> dict[str, TokenUsage]:
        """Each user's token count and latest use in one query, for every user or those of ``user_ids``; a user
        holding no token is absent."""
        statement = select(
            ApiTokenModel.user_id, func.count(), func.max(ApiTokenModel.last_used_at)
        ).group_by(ApiTokenModel.user_id)
        if user_ids is not None:
            statement = statement.where(any_of(ApiTokenModel.user_id, user_ids))
        result = await self._session.execute(statement)
        return {
            user_id: TokenUsage(count=count, last_used_at=last_used_at) for user_id, count, last_used_at in result.all()
        }

    async def create(self, token: ApiToken) -> ApiToken:
        self._session.add(
            ApiTokenModel(
                id=token.id,
                user_id=token.user_id,
                name=token.name,
                token_hash=token.token_hash,
                token_prefix=token.token_prefix,
                created_by=token.created_by,
                expires_at=token.expires_at,
                last_used_at=token.last_used_at,
                created_at=token.created_at,
                mcp_only=token.mcp_only,
                oauth_client_id=token.oauth_client_id,
                resource=token.resource,
                refresh_token_hash=token.refresh_token_hash,
                previous_refresh_token_hash=token.previous_refresh_token_hash,
                refresh_expires_at=token.refresh_expires_at,
            )
        )
        await self._session.flush()
        return token

    async def touch_last_used(self, token_id: str, when: datetime, granularity: timedelta) -> None:
        """Stamp a token's use at ``when`` if its stamp is ``granularity`` old or older by then.

        Of concurrent calls that all found the stamp due, the first stamps and the others change nothing.
        """
        await self._session.execute(
            update(ApiTokenModel)
            .where(ApiTokenModel.id == token_id, ApiTokenModel.last_used_at <= when - granularity)
            .values(last_used_at=when)
        )

    async def touch_first_use(self, token_id: str, when: datetime) -> bool:
        """Stamp a token's first use, unless a use is stamped already; whether this call stamped it.

        A concurrent first use waits on the row's lock, then finds the stamp and changes nothing.
        """
        result = await self._session.execute(
            update(ApiTokenModel)
            .where(ApiTokenModel.id == token_id, ApiTokenModel.last_used_at.is_(None))
            .values(last_used_at=when)
        )
        return bool(result.rowcount == 1)  # type: ignore[attr-defined]

    async def delete(self, user_id: str, token_id: str) -> ApiToken | None:
        """Revoke one of a user's tokens; the token as it was, or None when the user has no such token."""
        result = await self._session.execute(
            delete(ApiTokenModel)
            .where(ApiTokenModel.id == token_id, ApiTokenModel.user_id == user_id)
            .returning(ApiTokenModel)
        )
        model = result.scalar_one_or_none()
        return self._to_domain(model) if model else None

    # --- App connections (api.oauth) --------------------------------------------------------------

    async def get_grant(self, token_hash: str) -> ApiToken | None:
        """The app connection whose access token has this hash, expired or not; None for any other token or none."""
        result = await self._session.execute(
            select(ApiTokenModel).where(ApiTokenModel.token_hash == token_hash, ApiTokenModel.oauth_client_id.is_not(None))
        )
        model = result.scalar_one_or_none()
        return self._to_domain(model) if model else None

    async def get_grant_by_refresh(self, refresh_hash: str) -> tuple[ApiToken, User] | None:
        """The app connection whose refresh token, or the one it replaced, has this hash, and its user, in one
        statement; None when no connection holds it."""
        result = await self._session.execute(
            select(ApiTokenModel, UserModel)
            .join(UserModel, UserModel.id == ApiTokenModel.user_id)
            .where(
                or_(
                    ApiTokenModel.refresh_token_hash == refresh_hash,
                    ApiTokenModel.previous_refresh_token_hash == refresh_hash,
                )
            )
        )
        row = result.first()
        if row is None:
            return None
        token, user = row
        return self._to_domain(token), UserRepository(self._session)._to_domain(user)

    async def has_grant(self, client_id: str) -> bool:
        """Whether any user holds a connection of the app ``client_id``."""
        result = await self._session.execute(select(exists().where(ApiTokenModel.oauth_client_id == client_id)))
        return bool(result.scalar())

    async def rotate(self, token: ApiToken, refresh_hash: str) -> bool:
        """Store ``token``'s new secrets and expiries, if its refresh token still has ``refresh_hash``: one
        compare-and-swap, false when another refresh swapped first."""
        result = await self._session.execute(
            update(ApiTokenModel)
            .where(ApiTokenModel.id == token.id, ApiTokenModel.refresh_token_hash == refresh_hash)
            .values(
                token_hash=token.token_hash,
                token_prefix=token.token_prefix,
                expires_at=token.expires_at,
                refresh_token_hash=token.refresh_token_hash,
                previous_refresh_token_hash=token.previous_refresh_token_hash,
                refresh_expires_at=token.refresh_expires_at,
            )
            .execution_options(synchronize_session=False)
        )
        return bool(result.rowcount == 1)  # type: ignore[attr-defined]

    async def delete_grant(self, token_id: str) -> ApiToken | None:
        """End one app connection; it as it was, or None when it is gone or no app connection."""
        result = await self._session.execute(
            delete(ApiTokenModel)
            .where(ApiTokenModel.id == token_id, ApiTokenModel.oauth_client_id.is_not(None))
            .returning(ApiTokenModel)
        )
        model = result.scalar_one_or_none()
        return self._to_domain(model) if model else None

    async def delete_grants(self, user_id: str, client_id: str) -> list[ApiToken]:
        """End a user's connections of the app ``client_id``; each as it was."""
        result = await self._session.execute(
            delete(ApiTokenModel)
            .where(ApiTokenModel.user_id == user_id, ApiTokenModel.oauth_client_id == client_id)
            .returning(ApiTokenModel)
        )
        return [self._to_domain(model) for model in result.scalars().all()]

    async def delete_lapsed_grants(self, now: datetime) -> int:
        """Delete the app connections whose refresh token lapsed by ``now``; how many."""
        result = await self._session.execute(
            delete(ApiTokenModel).where(
                ApiTokenModel.oauth_client_id.is_not(None), ApiTokenModel.refresh_expires_at <= now
            )
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    @staticmethod
    def _to_domain(model: ApiTokenModel) -> ApiToken:
        return ApiToken(
            id=model.id,
            user_id=model.user_id,
            name=model.name,
            token_hash=model.token_hash,
            token_prefix=model.token_prefix,
            created_by=model.created_by,
            expires_at=model.expires_at,
            last_used_at=model.last_used_at,
            created_at=model.created_at,
            mcp_only=model.mcp_only,
            oauth_client_id=model.oauth_client_id,
            resource=model.resource,
            refresh_token_hash=model.refresh_token_hash,
            previous_refresh_token_hash=model.previous_refresh_token_hash,
            refresh_expires_at=model.refresh_expires_at,
        )


class OAuthClientRepository:
    """The apps that registered themselves for app sign-in."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, client: OAuthClient) -> None:
        self._session.add(
            OAuthClientModel(
                id=client.id,
                client_name=client.client_name,
                redirect_uris=client.redirect_uris,
                software_id=client.software_id,
                software_version=client.software_version,
                created_at=client.created_at,
                granted_at=client.granted_at,
            )
        )
        await self._session.flush()

    async def get(self, client_id: str) -> OAuthClient | None:
        model = await self._session.get(OAuthClientModel, client_id)
        if model is None:
            return None
        return OAuthClient(
            id=model.id,
            client_name=model.client_name,
            redirect_uris=list(model.redirect_uris),
            software_id=model.software_id,
            software_version=model.software_version,
            created_at=model.created_at,
            granted_at=model.granted_at,
        )

    async def mark_granted(self, client_id: str, when: datetime) -> None:
        """Note the app's first connection at ``when``; nothing for a later one, or for an id no registration has."""
        await self._session.execute(
            update(OAuthClientModel)
            .where(OAuthClientModel.id == client_id, OAuthClientModel.granted_at.is_(None))
            .values(granted_at=when)
        )

    async def delete_unused(self, before: datetime) -> int:
        """Delete the registrations made before ``before`` that were never granted a connection; how many."""
        result = await self._session.execute(
            delete(OAuthClientModel).where(OAuthClientModel.granted_at.is_(None), OAuthClientModel.created_at < before)
        )
        return int(result.rowcount)  # type: ignore[attr-defined]
