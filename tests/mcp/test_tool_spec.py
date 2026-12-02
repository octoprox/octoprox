# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""A tool's wrapper answers the errors REST answers with REST's message, keeps any other error to the server, cuts a
read at its timeout, and gives the hints of the tool's catalogue entry; a tool's caller is never one of its arguments."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg.exceptions  # type: ignore[import-untyped]
import pytest
import redis.exceptions
import sqlalchemy.exc
import structlog
from mcp import Client
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel
from starlette.testclient import TestClient

from api.mcp.tools.spec import ToolSpec
from api.models.mcp_catalogue import McpTool
from api.models.user import UserRole
from api.services.errors import ConflictError, NotFoundError
from tests.mcp.conftest import McpClient, Tokens

READ = McpTool("octoprox_probe", "Probe", UserRole.VIEWER)
# A connection Postgres dropped mid-request, as SQLAlchemy wraps it: the statement and its parameters in its text.
LOST = sqlalchemy.exc.DBAPIError(
    "UPDATE users SET password_hash = $1",
    ("secret-hash",),
    Exception("connection was closed in the middle of operation"),
    connection_invalidated=True,
)
# Postgres refusing the connection while the pool connects: no statement.
REFUSED = sqlalchemy.exc.DBAPIError(
    None, None, asyncpg.exceptions.CannotConnectNowError("starting up")
)


class Answer(BaseModel):
    value: str


def _probe(behaviour: Callable[[], Awaitable[None]]) -> Callable[..., Awaitable[Answer]]:
    """A tool that does ``behaviour``, then answers."""

    async def octoprox_probe(value: str) -> Answer:
        """Answers ``value``."""
        await behaviour()
        return Answer(value=value)

    return octoprox_probe


async def _call(spec: ToolSpec, **arguments: Any) -> Any:
    """``spec``'s tool called through an in-process client of a server it is registered on."""
    server: MCPServer[Any] = MCPServer("probe")
    spec.register(server)
    async with Client(server) as client:
        return await client.call_tool(spec.tool.name, {"value": "v", **arguments})


def _raising(error: BaseException) -> Callable[[], Awaitable[None]]:
    async def behaviour() -> None:
        raise error

    return behaviour


async def _nothing() -> None:
    return None


class TestErrors:
    @pytest.mark.parametrize(
        ("error", "text"),
        [
            (NotFoundError("Project not found"), "Project not found"),
            (
                ConflictError("Exit reputation is off for this project"),
                "Exit reputation is off for this project",
            ),
            (
                ConnectionError("connection refused by 10.0.0.5"),
                "Postgres cannot be reached; try again shortly",
            ),
            (
                redis.exceptions.ConnectionError("Error 111"),
                "Redis cannot be reached; try again shortly",
            ),
            (LOST, "Postgres cannot be reached; try again shortly"),
            (REFUSED, "Postgres cannot be reached; try again shortly"),
        ],
    )
    async def test_an_error_rest_answers_has_rest_s_message(
        self, error: Exception, text: str
    ) -> None:
        result = await _call(ToolSpec(READ, _probe(_raising(error)), "Probes.", timeout_seconds=5))

        assert result.is_error is True
        assert result.content[0].text == f"Error executing tool octoprox_probe: {text}"

    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("password=hunter2"),
            # A statement that failed on a live connection: a bug, not an outage.
            sqlalchemy.exc.DBAPIError("SELECT $1", ("hunter2",), Exception("syntax error")),
        ],
    )
    async def test_any_other_error_stays_on_the_server(self, error: Exception) -> None:
        result = await _call(ToolSpec(READ, _probe(_raising(error)), "Probes."))

        assert result.is_error is True
        assert result.content[0].text == "Error executing tool octoprox_probe"

    async def test_a_lost_connection_is_logged_without_its_statement(self) -> None:
        with structlog.testing.capture_logs() as logs:
            await _call(ToolSpec(READ, _probe(_raising(LOST)), "Probes.", timeout_seconds=5))

        [refused] = [
            log for log in logs if log["event"] == "Tool refused: a store cannot be reached"
        ]
        assert (refused["store"], refused["tool"]) == ("Postgres", "octoprox_probe")
        assert refused["error"] == "Exception: connection was closed in the middle of operation"


class TestTimeout:
    async def test_a_read_is_cut_at_its_timeout(self) -> None:
        result = await _call(
            ToolSpec(READ, _probe(lambda: asyncio.sleep(5)), "Probes.", timeout_seconds=0.05)
        )

        assert result.is_error is True
        assert (
            result.content[0].text
            == "Error executing tool octoprox_probe: No answer within 0.05 s; try again shortly"
        )

    async def test_a_write_has_none(self) -> None:
        write = McpTool("octoprox_probe", "Probe", UserRole.EDITOR, changes=True)

        result = await _call(ToolSpec(write, _probe(lambda: asyncio.sleep(0.1)), "Probes."))

        assert result.is_error is False
        assert result.structured_content == {"value": "v"}


class Seen(BaseModel):
    at: datetime


class Times(BaseModel):
    at: datetime
    checked_at: datetime | None
    seen: list[Seen]
    by_place: dict[str, Seen]


class TestTimes:
    async def test_a_time_without_an_offset_is_answered_as_utc(self) -> None:
        stored = datetime(2026, 12, 2, 11, 34, 4, 196427)
        local = datetime(2026, 12, 2, 12, 34, tzinfo=timezone(timedelta(hours=1)))

        async def octoprox_probe(value: str) -> Times:
            """Answers the times."""
            return Times(
                at=stored,
                checked_at=local,
                seen=[Seen(at=stored)],
                by_place={"GB": Seen(at=stored)},
            )

        result = await _call(ToolSpec(READ, octoprox_probe, "Probes."))

        assert result.structured_content == {
            "at": "2026-12-02T11:34:04.196427Z",
            "checked_at": "2026-12-02T12:34:00+01:00",
            "seen": [{"at": "2026-12-02T11:34:04.196427Z"}],
            "by_place": {"GB": {"at": "2026-12-02T11:34:04.196427Z"}},
        }


class TestRegistration:
    async def test_the_hints_are_the_catalogue_entry_s(self) -> None:
        pause = McpTool(
            "octoprox_pause",
            "Pause",
            UserRole.EDITOR,
            changes=True,
            destructive=True,
            idempotent=False,
        )
        server: MCPServer[Any] = MCPServer("probe")
        for tool in (READ, pause):
            ToolSpec(tool, _probe(_nothing), f"{tool.title}s.").register(server)

        async with Client(server) as client:
            listed = {tool.name: tool for tool in (await client.list_tools()).tools}

        hints = {
            name: tool.annotations.model_dump(exclude_none=True)
            for name, tool in listed.items()
            if tool.annotations is not None
        }
        assert hints == {
            "octoprox_probe": {
                "title": "Probe",
                "read_only_hint": True,
                "destructive_hint": False,
                "idempotent_hint": True,
                "open_world_hint": False,
            },
            "octoprox_pause": {
                "title": "Pause",
                "read_only_hint": False,
                "destructive_hint": True,
                "idempotent_hint": False,
                "open_world_hint": False,
            },
        }
        assert (listed["octoprox_pause"].title, listed["octoprox_pause"].description) == (
            "Pause",
            "Pauses.",
        )

    def test_the_caller_is_no_argument(self, async_client: TestClient, tokens: Tokens) -> None:
        [ip] = [
            tool
            for tool in McpClient(async_client, tokens.viewer).tools()
            if tool["name"] == "octoprox_ip"
        ]

        assert set(ip["inputSchema"]["properties"]) == {"ip", "project"}
        assert ip["inputSchema"]["required"] == ["ip"]
        assert ip["outputSchema"]["title"] == "IpReport"
