"""Event-loop helper. psycopg 3 (LangGraph's Postgres checkpointer) cannot run on Windows' default
ProactorEventLoop, so every entry point (API launcher, Celery tasks) starts its loop through `run`."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

T = TypeVar("T")


def loop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro, loop_factory=loop_factory())
