# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Fixed-window request limits shared by every api through Redis."""

from __future__ import annotations

import math
import time
from typing import Any

import structlog

from api.db.redis import RedisClient

logger = structlog.get_logger()


class FixedWindow:
    """At most ``limit`` hits per key in each window of ``seconds``, counted with INCR and EXPIRE in one MULTI.

    ``key_format`` names the key with the window's number (epoch seconds // ``seconds``) as ``{window}``, beside
    the fields each hit gives; a count goes ``ttl_seconds`` after its window's last hit.
    """

    def __init__(self, key_format: str, *, limit: int, seconds: int, ttl_seconds: int) -> None:
        self.key_format = key_format
        self.limit = limit
        self.seconds = seconds
        self.ttl_seconds = ttl_seconds

    async def hit(self, redis: RedisClient, **fields: Any) -> int | None:
        """Count one hit; None while the window allows it, else the whole seconds until the window ends.

        A Redis error propagates, so the caller answers as for any store that does not answer.
        """
        now = time.time()
        window = int(now // self.seconds)
        key = self.key_format.format(window=window, **fields)
        pipe = redis.client.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, self.ttl_seconds)
        count, _ = await pipe.execute()
        if count <= self.limit:
            return None
        if count == self.limit + 1:
            # Once per key and window, however long the caller keeps trying.
            logger.info("Rate limit reached", limit=self.limit, seconds=self.seconds, **fields)
        return self._left(window, now)

    async def full(self, redis: RedisClient, **fields: Any) -> int | None:
        """Count nothing; the whole seconds until the window ends once it holds ``limit`` hits, else None."""
        now = time.time()
        window = int(now // self.seconds)
        count = await redis.client.get(self.key_format.format(window=window, **fields))
        if count is None or int(count) < self.limit:
            return None
        return self._left(window, now)

    def _left(self, window: int, now: float) -> int:
        """The whole seconds from ``now`` until ``window`` ends, at least one."""
        return max(1, math.ceil((window + 1) * self.seconds - now))
