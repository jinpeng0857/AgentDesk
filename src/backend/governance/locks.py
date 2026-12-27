"""Short-lived distributed execution locks for write tool governance.

Per AGENTS.md §5 and H-25:
- Redis locks only narrow the concurrent execution window.
- PostgreSQL ``tool_operations`` unique constraints and leases remain the
  authoritative source of truth.
- Lock release or expiration is never treated as proof that a write did not occur.
"""

from __future__ import annotations

import contextlib
from typing import Any, Protocol

from redis.exceptions import RedisError

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


class ExecutionLock(Protocol):
    """Minimal mutex contract for narrowing concurrent write execution windows."""

    async def acquire(self, key: str, *, token: str, ttl_s: int) -> bool: ...

    async def release(self, key: str, *, token: str) -> None: ...


class RedisExecutionLock:
    """Best-effort Redis SET NX EX mutex with token-checked Lua release."""

    def __init__(self, redis_client: Any) -> None:
        self._redis = redis_client

    async def acquire(self, key: str, *, token: str, ttl_s: int) -> bool:
        try:
            acquired = await self._redis.set(key, token, nx=True, ex=max(1, ttl_s))
        except (RedisError, OSError, TimeoutError):
            # Fall back to PostgreSQL tool_operations unique constraint & lease.
            return True
        return bool(acquired)

    async def release(self, key: str, *, token: str) -> None:
        with contextlib.suppress(RedisError, OSError, TimeoutError):
            await self._redis.eval(_RELEASE_LOCK_LUA, 1, key, token)
