# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""What a service refuses with, so routes and MCP tools answer it alike.

Each error's message is meant for the user; uniqueness is left to the
database, since only an index holds across processes, and
:func:`name_conflict` translates the ``IntegrityError`` a conflict raises at
commit. None subclasses ``TimeoutError``, ``ConnectionError`` or ``OSError``,
which the routes answer as a store that cannot be reached
(:data:`UNAVAILABLE_ERRORS`).
"""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import asyncpg.exceptions  # type: ignore[import-untyped]
import redis.exceptions
import sqlalchemy.exc
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from api.core.logging import error_label, error_text
from api.models.tunnel import TunnelAddressError, TunnelValidationError
from api.providers.registry import UnknownProviderError
from api.providers.sdk.validation import ConfigValidationError

# How many names a lookup by name that found nothing offers instead.
_KNOWN_NAMES = 20


class NotFoundError(LookupError):
    """The entity a write names does not exist, or belongs to another project (404)."""

    @classmethod
    def unknown(cls, kind: str, ref: str, names: Iterable[str]) -> NotFoundError:
        """No ``kind`` is named ``ref``: the error offers the known names, the first ``_KNOWN_NAMES`` by name."""
        ordered = sorted(names)
        shown = ", ".join(ordered[:_KNOWN_NAMES]) or "none"
        left = len(ordered) - _KNOWN_NAMES
        return cls(f"No {kind} is named {ref!r}. Known: {f'{shown} ({left} more)' if left > 0 else shown}")


class WriteRejectedError(ValueError):
    """The write breaks a rule the stored rows or the request must keep (400)."""


class NameConflictError(WriteRejectedError):
    """A name or username that must be unique is taken by another row (400)."""


class InvalidConfigError(ValueError):
    """A config failed its validator; the message lists what is wrong (422)."""


class InputRejectedError(ValueError):
    """A read refuses an argument that names nothing it can read, such as a site that is a public suffix (400)."""

    @classmethod
    def ambiguous(cls, kind: str, ref: str, names: Iterable[str]) -> InputRejectedError:
        """``ref`` names several ``kind`` rows only in another case: the error lists them and asks for an exact name."""
        return cls(f"{ref!r} names several {kind}s ({', '.join(sorted(names))}); use the exact name or id")


class ForbiddenError(Exception):
    """The caller may not do this with these arguments, whatever the endpoint lets its role do (403)."""


class ConflictError(Exception):
    """The write cannot apply to the entity as it stands, such as a built-in provider or an id taken (409)."""


class HostConfirmationError(ConflictError):
    """A provider write names egress hosts the caller has not confirmed; the answer lists them beside the message (409)."""

    def __init__(self, egress_hosts: list[str], unconfirmed_hosts: list[str]) -> None:
        super().__init__("Confirm the hosts this provider will send credentials to")
        self.egress_hosts = egress_hosts
        self.unconfirmed_hosts = unconfirmed_hosts


class UpstreamError(Exception):
    """A vendor or a download the request relies on refused or failed; the message says how (502)."""


class TimedOutError(Exception):
    """A read took longer than it may; the message says what to narrow (504)."""


class UnavailableError(Exception):
    """Something the request needs cannot be reached right now; the client is told to try again shortly (503)."""

    @classmethod
    def of_store(cls, store: str) -> UnavailableError:
        """A store of :data:`UNAVAILABLE_ERRORS` that did not answer, named and never its error."""
        return cls(f"{store} cannot be reached; try again shortly")


# The errors whose message is meant for the user: REST answers each with its
# status (api.routes.common) and an MCP tool with the same message. The
# tunnel models' own errors are the tunnel services' refusals.
USER_ERRORS: tuple[type[Exception], ...] = (
    NotFoundError,
    WriteRejectedError,
    InvalidConfigError,
    InputRejectedError,
    ForbiddenError,
    ConflictError,
    UpstreamError,
    TimedOutError,
    UnavailableError,
    TunnelValidationError,
    TunnelAddressError,
)

# The errors that mean a store did not answer, not that the request or the
# code is wrong, by the store the answer names. While the pool connects the
# socket's own errors come as they are; a server that refuses the connection
# comes wrapped in a DBAPIError (POSTGRES_REFUSALS), as does a connection lost
# during a request (see unavailable_store). redis-py wraps its own socket
# errors, so the builtin ones are Postgres's.
UNAVAILABLE_ERRORS: dict[type[Exception], str] = {
    ConnectionError: "Postgres",
    TimeoutError: "Postgres",
    # The database host's name did not resolve: a DNS outage, or Postgres's address moving.
    socket.gaierror: "Postgres",
    # No pooled connection came free within the pool's timeout.
    sqlalchemy.exc.TimeoutError: "Postgres",
    redis.exceptions.ConnectionError: "Redis",
    redis.exceptions.TimeoutError: "Redis",
}
# What asyncpg raises when the server refuses a connection: it is starting up
# or shutting down, has no connection slot left, or answers the login with a
# connection error (SQLSTATE class 08, as a pooler does). SQLAlchemy wraps it
# in a DBAPIError without a statement, under the dialect's emulated error (see
# driver_error). A statement on a live connection can meet class 08 too, as a
# protocol violation: a bug, not a refusal, so only an error without a
# statement counts.
POSTGRES_REFUSALS = (
    asyncpg.exceptions.PostgresConnectionError,
    asyncpg.exceptions.CannotConnectNowError,
    asyncpg.exceptions.TooManyConnectionsError,
)


def unavailable_store(exc: Exception) -> str | None:
    """The store ``exc`` says cannot be reached: one of :data:`UNAVAILABLE_ERRORS`, or a Postgres connection refused or
    lost during the request; None for any other error, a database error included."""
    if isinstance(exc, sqlalchemy.exc.DBAPIError):
        return "Postgres" if lost_connection(exc) else None
    return next((store for error, store in UNAVAILABLE_ERRORS.items() if isinstance(exc, error)), None)


def lost_connection(exc: sqlalchemy.exc.DBAPIError) -> bool:
    """Whether ``exc`` is a Postgres connection that broke during the request, or one the server refused while the pool
    connected, where SQLAlchemy's error carries no statement (:data:`POSTGRES_REFUSALS`)."""
    return exc.connection_invalidated or (exc.statement is None and isinstance(driver_error(exc), POSTGRES_REFUSALS))


def driver_error(exc: sqlalchemy.exc.DBAPIError) -> Exception | None:
    """The driver's own error under ``exc``: asyncpg's, under the dialect's emulated one; None when there is none.

    Not ``exc.driver_exception``, which raises when there is none, as for a cached statement gone stale.
    """
    orig = exc.orig
    return orig.orig if isinstance(orig, sqlalchemy.exc.EmulatedDBAPIException) else orig


def store_error_text(exc: Exception) -> str:
    """How a log line names the error of a store that cannot be reached: a DBAPIError by its driver's error, since the
    statement and its parameters in its own text may hold secrets."""
    if isinstance(exc, sqlalchemy.exc.DBAPIError) and exc.orig is not None:
        return error_label(driver_error(exc) or exc.orig)
    return error_text(exc)


def name_conflict(exc: IntegrityError, messages: Mapping[str, str]) -> NameConflictError:
    """The conflict a unique index of ``messages`` reports, as the message mapped to that index.

    ``messages`` maps a unique index or constraint name to the message for the
    user; any other integrity error is re-raised unchanged, and callers raise
    the result ``from None`` to keep the SQL in the cause from the user.
    """
    reported = str(exc.orig or exc)
    for index, message in messages.items():
        if f'"{index}"' in reported:
            return NameConflictError(message)
    raise exc


def validated(validate: Callable[[dict[str, Any]], dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    """``validate(config)``, with every way a config validator refuses turned into :class:`InvalidConfigError`.

    Validators raise an unknown provider type, the SDK's field errors,
    pydantic's model errors (whose messages are joined) or a plain
    ``ValueError``.
    """
    try:
        return validate(config)
    except (UnknownProviderError, ConfigValidationError) as exc:
        raise InvalidConfigError(str(exc)) from None
    except ValidationError as exc:
        raise InvalidConfigError("; ".join(error.get("msg", str(error)) for error in exc.errors())) from None
    except ValueError as exc:
        raise InvalidConfigError(str(exc)) from None
