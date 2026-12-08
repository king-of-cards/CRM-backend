"""Per-request memo: a value loaded once is reused for the rest of the same GET request, so one page
request doesn't load the same table several times (e.g. every CRM spin lead for the vendor
assignment map, the list and the filter options).

Only GET / HEAD requests get a memo (RequestMemoMiddleware), and it lives only as long as that
request: nothing is shared between requests, so nothing can be stale. Outside a request (scripts,
background cache refreshes, tests calling services directly) get() simply builds every time.
Keys hold the database session object, so values are never shared between sessions.
access.forget() also clears it (a change inside a request starts from fresh data).

The worker threads FastAPI runs endpoints and dependencies in get a copy of the request's context,
which points to the same dict.
"""
import logging
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_memo: ContextVar[dict | None] = ContextVar("request_memo", default=None)
_on_end: ContextVar[list | None] = ContextVar("request_memo_on_end", default=None)

MEMO_METHODS = frozenset({"GET", "HEAD"})


def get(key: Hashable, build: Callable[[], Any]) -> Any:
    memo = _memo.get()
    if memo is None:
        return build()
    if key not in memo:
        memo[key] = build()
    return memo[key]


def on_end(callback: Callable[[], Any]) -> None:
    """Run callback when the current GET request ends (e.g. close a session it opened)."""
    callbacks = _on_end.get()
    if callbacks is not None:
        callbacks.append(callback)


def has(key: Hashable) -> bool:
    memo = _memo.get()
    return memo is not None and key in memo


def active() -> bool:
    """Inside a GET / HEAD request (the memo exists)."""
    return _memo.get() is not None


@contextmanager
def scope() -> Iterator[None]:
    """A memo for background work outside a request (the cache warm-up): it then reads and fills the
    same caches a GET request would."""
    token = _memo.set({})
    try:
        yield
    finally:
        _memo.reset(token)


def clear() -> None:
    memo = _memo.get()
    if memo is not None:
        memo.clear()


class RequestMemoMiddleware:
    """Pure ASGI middleware: a fresh memo for each GET / HEAD request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in MEMO_METHODS:
            await self.app(scope, receive, send)
            return
        token = _memo.set({})
        callbacks: list = []
        end_token = _on_end.set(callbacks)
        try:
            await self.app(scope, receive, send)
        finally:
            for callback in callbacks:
                try:
                    callback()
                except Exception:  # noqa: BLE001
                    logging.getLogger(__name__).warning("request_memo: on_end callback failed", exc_info=True)
            _on_end.reset(end_token)
            _memo.reset(token)
