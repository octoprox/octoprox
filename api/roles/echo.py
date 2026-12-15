# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The echo role's app: ``/echo`` without the rest of Octoprox.

An install that keeps Octoprox on a private network runs it on a public host
and points ``echo_url`` at it; it reads the settings the api's ``/echo`` reads
and needs no Postgres, no Redis and no secret. Like the api's, each answer's
``Alt-Svc`` advertises the node's HTTP/3 echo while it runs, else ``clear``.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request, Response

from api import __version__
from api.core.client_address import client_ip, forwarded_for_of, parse_trusted
from api.geo.echo import EchoResponse, build_echo

if TYPE_CHECKING:
    from api.core.config import Settings
    from api.geo.store import GeoDatabaseStore
    from api.roles.node import Node

# What the app's lifespan is: the node's start and stop around serving.
Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def create_echo_app(settings: Settings, *, lifespan: Lifespan) -> FastAPI:
    """The app of a process of role ``echo``: ``/echo`` over the node's configured IP databases."""
    trusted = parse_trusted(settings.geo_echo_trusted_proxies)
    app = FastAPI(title="Octoprox Echo", version=__version__, lifespan=lifespan)

    @app.get("/echo", response_model=EchoResponse, response_model_exclude_none=True, tags=["Echo"])
    async def echo(request: Request, response: Response, nonce: str | None = None) -> EchoResponse:
        """Report the caller's IP and, with a database loaded, where it is.

        Requested through a proxy this returns the proxy's exit; behind a load
        balancer, list its addresses in ``geo.echo.trusted_proxies`` so the client
        IP is read from ``X-Forwarded-For`` instead of the balancer's.
        """
        peer = request.client.host if request.client else None
        ip = client_ip(peer, forwarded_for_of(request.headers), trusted)
        if ip is None:
            raise HTTPException(status_code=400, detail="Could not determine the client address")
        node: Node = request.app.state.node
        response.headers["Alt-Svc"] = node.echo_alt_svc
        return build_echo(ip, _store_of(node), nonce)

    return app


def _store_of(node: Node) -> GeoDatabaseStore:
    """The echo node's database store, which its lifespan built and synced before serving."""
    store = node.echo_store
    if store is None:
        raise RuntimeError("the echo app runs on a node of role echo")
    return store
