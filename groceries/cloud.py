"""Bridge from Django's sync world to the async ``ourgroceries`` client.

One asyncio loop runs on a daemon thread and owns one signed-in client.
Reads are cached; the last good answer of each read is kept too, so the page
can keep showing a list (marked "Not updating") while OurGroceries is down.

``ourgroceries`` 1.7.0 opens its own ``aiohttp.ClientSession`` for every call:

- without ``trust_env``, so on a hub (no DNS; egress only through the
  supervisor's HTTPS_PROXY) it would never connect;
- without checking the HTTP status (other than 401, where it signs in again
  once), so a 429 or 500 with a JSON body would look like success.

:func:`use_proxy_env` gives the module an aiohttp whose sessions trust the
proxy environment and raise :class:`HttpStatus` for any error status but 401.

Every failure is sorted into one of:

- :class:`Rejected`: OurGroceries definitely didn't make the change (an error
  status, a refused connection, an answer that says it failed);
- :class:`Unknown`: the request may have reached OurGroceries and we can't
  tell whether it took (timeouts, dropped connections, unreadable answers).
  Callers reconcile from a fresh read or say the outcome is unknown.

The library logs the session cookie at DEBUG. Its DEBUG records are dropped
here, whatever level the app logs at (``BDH_LOG_LEVEL=DEBUG`` included).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from typing import Any, Awaitable, Callable

from bdh_sdk import secrets
from bdh_sdk.settings import app_setting

APP = "groceries"
logger = logging.getLogger(__name__)

#: Seconds the library waits for one HTTP request.
LIB_TIMEOUT = 20
#: Seconds to wait for one call: a sign-in (3 requests) plus the call and its one 401 retry.
CALL_TIMEOUT = 5 * LIB_TIMEOUT + 5
#: Seconds to leave OurGroceries alone after a 429 (when it doesn't say).
COOLDOWN = 60
COOLDOWN_MAX = 300

#: Tests replace this with ``async def factory(email, password) -> client``.
client_factory: Callable[[str, str], Awaitable[Any]] | None = None


class NotConfigured(RuntimeError):
    """No OurGroceries email/password has been entered."""


class CloudError(RuntimeError):
    """OurGroceries failed or couldn't be reached."""


class LoginRefused(CloudError):
    """OurGroceries didn't accept the email or password."""


class Rejected(CloudError):
    """OurGroceries definitely didn't do it (nothing changed)."""


class Throttled(Rejected):
    """OurGroceries asked us to slow down (429); nothing was sent or done."""


class Unknown(CloudError):
    """The request may have reached OurGroceries: it may or may not have happened."""


class HttpStatus(Exception):
    """An HTTP error status from OurGroceries (raised inside the library's call)."""

    def __init__(self, status, retry_after=None):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


# ------------------------------------------------------------------ the library's logging

class _NoDebug(logging.Filter):
    """Drops the library's DEBUG records: one of them is the session cookie."""

    def filter(self, record):
        return record.levelno > logging.DEBUG


def quiet_library_logs():
    lib = logging.getLogger("ourgroceries")
    if lib.level == logging.NOTSET or lib.level < logging.INFO:
        lib.setLevel(logging.INFO)
    if not any(isinstance(f, _NoDebug) for f in lib.filters):
        lib.addFilter(_NoDebug())


quiet_library_logs()


# ------------------------------------------------------------------ credentials

def credentials() -> tuple[str, str]:
    email = app_setting(APP, "email", "") or ""
    password = secrets.get("password", app=APP) or ""
    return str(email).strip(), password


def configured() -> bool:
    email, password = credentials()
    return bool(email and password)


# ------------------------------------------------------------------ transport

async def _check_status(resp):
    # 401 is the library's: it signs in again once, then raises itself.
    if resp.status >= 400 and resp.status != 401:
        retry = None
        try:
            retry = float(resp.headers.get("Retry-After") or "")
        except (TypeError, ValueError):
            pass
        raise HttpStatus(resp.status, retry)


class _ProxyAiohttp:
    """``aiohttp`` whose sessions trust HTTPS_PROXY and check the status."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def ClientSession(self, *args, **kwargs):  # noqa: N802 - mirrors aiohttp
        kwargs.setdefault("trust_env", True)
        kwargs.setdefault("raise_for_status", _check_status)
        return self._real.ClientSession(*args, **kwargs)


def use_proxy_env(module=None):
    """Make ``module`` (``ourgroceries``) honour HTTPS_PROXY and HTTP errors. Idempotent."""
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


def classify(exc, *, write) -> CloudError:
    """The :class:`CloudError` an exception from a call stands for."""
    if isinstance(exc, CloudError):
        return exc
    if _login_refused(exc):
        return LoginRefused("OurGroceries didn't accept the email or password")
    import aiohttp

    if isinstance(exc, HttpStatus):
        if exc.status == 429:
            return Throttled("OurGroceries is busy (429)")
        if 400 <= exc.status < 500:
            return Rejected(f"OurGroceries refused it ({exc.status})")
        # A 5xx can come after the change was made (a gateway timing out on a slow write).
        return (Unknown if write else CloudError)(f"OurGroceries failed ({exc.status})")
    if isinstance(exc, aiohttp.ClientResponseError):
        # The library's own raise_for_status: a second 401 after signing in again.
        return Rejected(f"OurGroceries refused it ({exc.status})")
    if isinstance(exc, (aiohttp.ClientConnectorError, aiohttp.ClientProxyConnectionError,
                        aiohttp.ClientHttpProxyError, aiohttp.InvalidURL)):
        # The request never reached OurGroceries.
        return Rejected("Can't connect to OurGroceries")
    # Timeouts, dropped connections, unreadable answers: it may have been done.
    return (Unknown if write else CloudError)(exc.__class__.__name__)


def acked(answer) -> Any:
    """``answer`` if it reads as OurGroceries accepting a change, else raise.

    A change is answered with a JSON object. One that names an error is a
    refusal. Anything else that doesn't read as a yes (not an object, an
    empty one, ``success: false``) is :class:`Unknown`: callers then read the
    list to see what happened instead of trusting it either way.
    """
    if not isinstance(answer, dict) or not answer:
        raise Unknown("OurGroceries' answer wasn't readable")
    for k in ("error", "errors", "errorMessage", "errorCode"):
        if answer.get(k):
            raise Rejected("OurGroceries refused it")
    if str(answer.get("status") or "").lower() in ("error", "fail", "failed"):
        raise Rejected("OurGroceries refused it")
    if answer.get("success") is False or str(answer.get("success")).lower() == "false":
        raise Unknown("OurGroceries didn't say yes")
    return answer


async def _default_factory(email: str, password: str):
    module = use_proxy_env()
    client = module.OurGroceries(email, password, timeout=LIB_TIMEOUT)
    await client.login()
    return client


class _Bridge:
    def __init__(self):
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = None
        self._creds: tuple[str, str] | None = None
        self._login: asyncio.Future | None = None  # the sign-in in flight, shared
        self._cool_until = 0.0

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
                self._login = None
            return self._loop

    async def _client_for(self, creds):
        """The signed-in client; concurrent callers share one sign-in."""
        if self._client is not None and self._creds == creds:
            return self._client
        if self._login is not None and self._login[0] == creds:
            return await asyncio.shield(self._login[1])
        factory = client_factory or _default_factory
        task = asyncio.ensure_future(factory(*creds))
        self._login = (creds, task)
        try:
            client = await asyncio.shield(task)
        finally:
            if self._login is not None and self._login[1] is task:
                self._login = None
        self._client, self._creds = client, creds
        return client

    def cooling(self) -> float:
        return max(0.0, self._cool_until - time.monotonic())

    def call(self, fn: Callable[[Any], Awaitable[Any]], *, write=False) -> Any:
        """``fn(client)`` once. Never retried here: the library already signs in
        again on a 401, and a retried add could add twice."""
        creds = credentials()
        if not (creds[0] and creds[1]):
            raise NotConfigured("OurGroceries email and password aren't set")
        if self.cooling():
            raise Throttled("OurGroceries asked us to wait")

        async def run():
            try:
                client = await self._client_for(creds)
            except Exception as exc:  # noqa: BLE001
                raise _NotSent(exc) from exc
            return await fn(client)

        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(run(), loop)
        try:
            return future.result(CALL_TIMEOUT)
        except _NotSent as wrapped:
            exc = wrapped.inner
            err = classify(exc, write=False)
            if write and not isinstance(err, (Rejected, LoginRefused)):
                err = Rejected(str(err))  # signing in failed, so the change was never sent
        except concurrent.futures.TimeoutError as timeout:
            # Our wait ran out, or aiohttp's own timeout fired (the same class since Python 3.11).
            future.cancel()
            exc = timeout
            err = (Unknown if write else CloudError)("OurGroceries didn't answer in time")
        except Exception as other:  # noqa: BLE001
            exc = other
            err = classify(exc, write=write)
        self._after_failure(err, exc)
        if err is exc:
            raise err
        raise err from None

    def _after_failure(self, err, exc):
        if isinstance(err, LoginRefused):
            self._client, self._creds = None, None
        if isinstance(err, Throttled):
            wait = min(max(getattr(exc, "retry_after", None) or COOLDOWN, 5), COOLDOWN_MAX)
            self._cool_until = time.monotonic() + wait
            logger.warning("OurGroceries answered 429; leaving it alone for %.0f s", wait)

    def reset(self):
        self._client = None
        self._creds = None
        self._login = None
        self._cool_until = 0.0


class _NotSent(Exception):
    """Signing in failed, so the call itself was never sent."""

    def __init__(self, inner):
        super().__init__(str(inner))
        self.inner = inner


_bridge = _Bridge()

# ------------------------------------------------------------------ cached reads

_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, Any]] = {}
_last: dict[str, tuple[float, Any]] = {}
_inflight: dict[tuple[int, str], concurrent.futures.Future] = {}
_account: list = [None, 0]  # whose data the caches hold, and that account's generation


def _generation() -> int:
    """The current account's generation; a change of email or password drops every cached read."""
    creds = credentials()
    with _cache_lock:
        if _account[0] != creds:
            _cache.clear()
            _last.clear()
            _account[0] = creds
            _account[1] += 1
        return _account[1]


def read(key: str, ttl: float, fn: Callable[[Any], Awaitable[Any]], *, last_key: str | None = None,
         replaces: str | None = None) -> Any:
    """``fn(client)``'s result, cached under ``key`` for ``ttl`` seconds and
    remembered as the last good answer under ``last_key`` (default ``key``).

    Simultaneous reads of one key share a single request. ``replaces`` is a
    key prefix whose other entries the new value supersedes (older versions
    of a list), so they're dropped rather than kept until they expire.
    """
    gen = _generation()
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        shared = _inflight.get((gen, key))
        if shared is None:
            mine = _inflight[(gen, key)] = concurrent.futures.Future()
    if shared is not None:
        return shared.result(CALL_TIMEOUT + 5)
    try:
        value = _bridge.call(fn)
    except BaseException as exc:
        mine.set_exception(exc)
        raise
    finally:
        with _cache_lock:
            _inflight.pop((gen, key), None)
    mine.set_result(value)
    with _cache_lock:
        if _account[1] == gen:  # a read for an account that's since changed isn't kept
            if replaces:
                for k in [k for k in _cache if k.startswith(replaces) and k != key]:
                    del _cache[k]
            _cache[key] = (time.monotonic(), value)
            _last[last_key or key] = (time.time(), value)
    return value


def last(key: str):
    """``(epoch seconds, value)`` of ``key``'s last good read, or None."""
    with _cache_lock:
        return _last.get(key)


def write(fn: Callable[[Any], Awaitable[Any]], *, invalidate: tuple[str, ...] = ()) -> Any:
    """Run ``fn(client)`` once (never retried) and check OurGroceries accepted it.

    Raises :class:`Rejected` when it definitely didn't happen and
    :class:`Unknown` when it may have.
    """
    _generation()
    try:
        return acked(_bridge.call(fn, write=True))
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


def cache_size() -> int:
    with _cache_lock:
        return len(_cache)


def reset() -> None:
    """Forget the client and every cached read (tests, new credentials)."""
    _bridge.reset()
    with _cache_lock:
        _cache.clear()
        _last.clear()
        _inflight.clear()
        _account[0] = None
        _account[1] += 1
