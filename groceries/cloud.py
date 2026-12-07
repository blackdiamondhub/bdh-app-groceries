"""Bridge from Django's sync world to the async ``ourgroceries`` client.

One asyncio loop runs on a daemon thread and owns one signed-in client.
Reads are cached; the last good answer of each read is kept too, so the page
can keep showing a list (marked "Not updating") while OurGroceries is down.

``ourgroceries`` opens its own ``aiohttp.ClientSession`` for every call
without ``trust_env``, so on a hub (no DNS; egress only through the
supervisor's HTTPS_PROXY) it would never connect. :func:`use_proxy_env`
gives the module an aiohttp whose sessions default to ``trust_env=True``.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Awaitable, Callable

from bdh_sdk import secrets
from bdh_sdk.settings import app_setting

APP = "groceries"
logger = logging.getLogger(__name__)

#: Seconds to wait for one call (the library itself gives up after 30).
CALL_TIMEOUT = 40.0

#: Tests replace this with ``async def factory(email, password) -> client``.
client_factory: Callable[[str, str], Awaitable[Any]] | None = None


class NotConfigured(RuntimeError):
    """No OurGroceries email/password has been entered."""


class CloudError(RuntimeError):
    """OurGroceries failed or couldn't be reached."""


class LoginRefused(CloudError):
    """OurGroceries didn't accept the email or password."""


class Unknown(CloudError):
    """A write timed out: it may or may not have happened."""


def credentials() -> tuple[str, str]:
    email = app_setting(APP, "email", "") or ""
    password = secrets.get("password", app=APP) or ""
    return str(email).strip(), password


def configured() -> bool:
    email, password = credentials()
    return bool(email and password)


class _ProxyAiohttp:
    """``aiohttp`` with ``ClientSession(trust_env=True)`` by default."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def ClientSession(self, *args, **kwargs):  # noqa: N802 - mirrors aiohttp
        kwargs.setdefault("trust_env", True)
        return self._real.ClientSession(*args, **kwargs)


def use_proxy_env(module=None):
    """Make ``module`` (``ourgroceries``) honour HTTPS_PROXY. Idempotent."""
    if module is None:
        import ourgroceries as module
    current = module.aiohttp
    if not isinstance(current, _ProxyAiohttp):
        module.aiohttp = _ProxyAiohttp(current)
    return module


def _login_refused(exc) -> bool:
    try:
        from ourgroceries.exceptions import InvalidLoginException
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, InvalidLoginException)


async def _default_factory(email: str, password: str):
    module = use_proxy_env()
    client = module.OurGroceries(email, password)
    await client.login()
    return client


class _Bridge:
    def __init__(self):
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = None
        self._creds: tuple[str, str] | None = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None or not self._loop.is_running():
                loop = asyncio.new_event_loop()
                ready = threading.Event()

                def run():
                    asyncio.set_event_loop(loop)
                    loop.call_soon(ready.set)
                    loop.run_forever()

                threading.Thread(target=run, name="groceries-cloud", daemon=True).start()
                ready.wait(5)
                self._loop = loop
            return self._loop

    def submit(self, coro, unknown=False) -> Any:
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(CALL_TIMEOUT)
        except TimeoutError:
            future.cancel()
            raise (Unknown if unknown else CloudError)("OurGroceries didn't answer in time") from None

    async def _client_for(self, creds):
        if self._client is not None and self._creds == creds:
            return self._client
        self._client, self._creds = None, None
        factory = client_factory or _default_factory
        self._client = await factory(*creds)
        self._creds = creds
        return self._client

    async def _call(self, fn, creds, retry):
        try:
            client = await self._client_for(creds)
            return await fn(client)
        except Exception as exc:  # noqa: BLE001
            if _login_refused(exc) or isinstance(exc, LoginRefused) or not retry:
                raise
            # The library logs in again on a 401 itself; anything else gets one fresh client.
            logger.warning("OurGroceries call failed (%s); signing in again and retrying once",
                           exc.__class__.__name__)
            self._client, self._creds = None, None
            client = await self._client_for(creds)
            return await fn(client)

    def call(self, fn: Callable[[Any], Awaitable[Any]], *, write=False) -> Any:
        creds = credentials()
        if not (creds[0] and creds[1]):
            raise NotConfigured("OurGroceries email and password aren't set")
        try:
            # Writes are never retried here: a retried add could add twice.
            return self.submit(self._call(fn, creds, retry=not write), unknown=write)
        except CloudError:
            raise
        except Exception as exc:  # noqa: BLE001
            if _login_refused(exc):
                self._client, self._creds = None, None
                raise LoginRefused("OurGroceries didn't accept the email or password") from exc
            if write and isinstance(exc, asyncio.TimeoutError):
                raise Unknown("OurGroceries didn't answer in time") from exc
            raise CloudError(exc.__class__.__name__) from exc

    def reset(self):
        self._client = None
        self._creds = None


_bridge = _Bridge()

_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, Any]] = {}
_last: dict[str, tuple[float, Any]] = {}
_account: list = [None]  # whose data the caches hold


def _check_account():
    """Drop every cached read when the email or password changes."""
    creds = credentials()
    with _cache_lock:
        if _account[0] != creds:
            _cache.clear()
            _last.clear()
            _account[0] = creds


def read(key: str, ttl: float, fn: Callable[[Any], Awaitable[Any]], *, last_key: str | None = None) -> Any:
    """``fn(client)``'s result, cached under ``key`` for ``ttl`` seconds and
    remembered as the last good answer under ``last_key`` (default ``key``)."""
    _check_account()
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = _bridge.call(fn)
    with _cache_lock:
        _cache[key] = (time.monotonic(), value)
        _last[last_key or key] = (time.time(), value)
    return value


def last(key: str):
    """``(epoch seconds, value)`` of ``key``'s last good read, or None."""
    with _cache_lock:
        return _last.get(key)


def write(fn: Callable[[Any], Awaitable[Any]], *, invalidate: tuple[str, ...] = ()) -> Any:
    """Run ``fn(client)`` once (never retried); raises :class:`Unknown` on a timeout."""
    try:
        return _bridge.call(fn, write=True)
    finally:
        if invalidate:
            forget(*invalidate)


def forget(*prefixes: str) -> None:
    """Drop cached reads whose key starts with any of ``prefixes`` (all if none)."""
    with _cache_lock:
        if not prefixes:
            _cache.clear()
            return
        for k in [k for k in _cache if k.startswith(prefixes)]:
            del _cache[k]


def reset() -> None:
    """Forget the client and every cached read (tests, new credentials)."""
    _bridge.reset()
    with _cache_lock:
        _cache.clear()
        _last.clear()
        _account[0] = None
