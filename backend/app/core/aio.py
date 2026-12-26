"""취소돼도 끝까지 해야 하는 일."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


async def uninterrupted[T](coro: Coroutine[Any, Any, T]) -> T:
    """몇 번을 취소해도 coro 를 끝까지 수행한 뒤 취소를 전파한다."""
    task = asyncio.ensure_future(coro)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as err:
            cancelled = err
    result = task.result()
    if cancelled:
        raise cancelled
    return result
