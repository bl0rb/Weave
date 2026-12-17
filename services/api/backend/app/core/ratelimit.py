"""Fixed-window rate limiting, keyed per authenticated user.

The counters live in Weave-API's own database (`rate_limit_windows`, see
DatabaseRateLimiter), so every replica charges the same per-user budget --
an in-process counter would hand out one full budget per replica. One
short upsert per rate-limited request; this service has no Redis.
FixedWindowRateLimiter keeps the same logic in process memory for tests
that need an injectable clock.

Fixed-window, not sliding-window/token-bucket: the simplest implementation
that satisfies "at most N requests per rolling wall-clock minute" well
enough here -- its known limitation is up to a 2x burst right across a
window boundary (e.g. the limit's worth of requests in the last second of
one window, immediately followed by another limit's worth in the first
second of the next). Acceptable for a first cut; call out explicitly rather
than silently accepting it as if it were a sliding window.

Authenticated routes are keyed per user. Browser login and code exchange
use separate client-IP budgets. On authenticated routes, behind a shared NAT/reverse proxy every caller
would otherwise share one IP-scoped budget, letting one user's traffic
exhaust another's.

The limiter's clock is injectable (`FixedWindowRateLimiter(clock=...)`) so
tests can advance time deterministically without a real sleep -- see
tests/test_ratelimit.py.
"""

import ipaddress
import random
import time
from dataclasses import dataclass
from threading import Lock
from typing import Callable

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core import db as db_module
from app.core.auth import authorize_technical_route, get_credential_user, refresh_credential_user
from app.core.config import settings
from app.core.db import get_db
from app.core.request_id import RATE_LIMIT_HEADERS_KEY
from app.models.models import RateLimitWindow, User

_WINDOW_SECONDS = 60.0


@dataclass(frozen=True)
class RateLimitState:
    """What is left of a budget after a call was charged to it."""

    limit: int
    remaining: int
    # Seconds until the window ends, the same number as `Retry-After`.
    reset: int

    def headers(self) -> dict[str, str]:
        return {
            'X-RateLimit-Limit': str(self.limit),
            'X-RateLimit-Remaining': str(self.remaining),
            'X-RateLimit-Reset': str(self.reset),
        }


def _whole_seconds(seconds_left: float) -> int:
    """Rounded up, so a caller that waits this long is in the next window."""
    return max(0, int(seconds_left)) + 1


@dataclass
class _WindowState:
    window_start: float
    count: int


class FixedWindowRateLimiter:
    """Fixed-window counter per key. `limit` defaults to
    `settings.rate_limit_per_minute`, read at construction time (not on
    every call) so a test can override it per-instance without having to
    mutate the global settings object.
    """

    def __init__(
        self,
        *,
        limit: int | None = None,
        window_seconds: float = _WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = limit if limit is not None else settings.rate_limit_per_minute
        self._window_seconds = window_seconds
        self._clock = clock
        self._lock = Lock()
        self._state: dict[str, _WindowState] = {}

    def check(self, key: str, limit: int | None = None) -> RateLimitState:
        """Raise HTTP 429 (`Retry-After` and `X-RateLimit-*` headers) if
        `key` has already used up its budget in the current window; otherwise
        count this call and return what is left. `limit` replaces the
        instance's own one for this key."""
        if limit is None:
            limit = self._limit
        now = self._clock()
        with self._lock:
            state = self._state.get(key)
            if state is None or now - state.window_start >= self._window_seconds:
                state = self._state[key] = _WindowState(window_start=now, count=0)
            reset = _whole_seconds(self._window_seconds - (now - state.window_start))
            if state.count >= limit:
                raise _too_many_requests(limit, reset)
            state.count += 1
            return RateLimitState(limit, limit - state.count, reset)

    def reset(self) -> None:
        """Drop all tracked state -- used between pytest tests so one test's
        request volume never bleeds into the next's budget."""
        with self._lock:
            self._state.clear()


def _too_many_requests(limit: int, reset: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail='Rate limit exceeded',
        headers={'Retry-After': str(reset), **RateLimitState(limit, 0, reset).headers()},
    )


class DatabaseRateLimiter:
    """Fixed-window counter per key in the `rate_limit_windows` table,
    shared by all replicas. Windows are aligned to wall-clock time (not a
    per-process monotonic clock) so every replica agrees on them."""

    # Old windows are pruned on roughly one call in this many.
    _PRUNE_PROBABILITY = 0.01
    _KEEP_SECONDS = 3600

    def __init__(
        self,
        *,
        limit: int | None = None,
        window_seconds: float = _WINDOW_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._limit = limit if limit is not None else settings.rate_limit_per_minute
        self._window_seconds = window_seconds
        self._clock = clock

    def check(self, key: str, limit: int | None = None) -> RateLimitState:
        """Same contract as `FixedWindowRateLimiter.check`."""
        if limit is None:
            limit = self._limit
        now = self._clock()
        window_start = int(now // self._window_seconds * self._window_seconds)
        with db_module.SessionLocal() as db:
            dialect = db.get_bind().dialect.name
            insert = postgresql_insert if dialect == 'postgresql' else sqlite_insert
            statement = (
                insert(RateLimitWindow)
                .values(key=key, window_start=window_start, count=1)
                .on_conflict_do_update(
                    index_elements=['key', 'window_start'],
                    set_={'count': RateLimitWindow.count + 1},
                )
                .returning(RateLimitWindow.count)
            )
            count = db.execute(statement).scalar_one()
            if random.random() < self._PRUNE_PROBABILITY:
                db.execute(delete(RateLimitWindow).where(RateLimitWindow.window_start < window_start - self._KEEP_SECONDS))
            db.commit()
        reset = _whole_seconds(window_start + self._window_seconds - now)
        if count > limit:
            raise _too_many_requests(limit, reset)
        return RateLimitState(limit, limit - count, reset)

    def reset(self) -> None:
        with db_module.SessionLocal() as db:
            db.execute(delete(RateLimitWindow))
            db.commit()


# Module-level singleton every route dependency below shares. Tests swap
# this attribute out (`monkeypatch.setattr(ratelimit, 'rate_limiter', ...)`)
# with an instance built with an injected clock and/or a tighter limit --
# `enforce_rate_limit` below looks the name up in this module's namespace on
# every call, so it always sees whichever instance currently sits here.
rate_limiter: FixedWindowRateLimiter | DatabaseRateLimiter = DatabaseRateLimiter()


def trusted_login_proxy(request: Request) -> bool:
    try:
        peer = ipaddress.ip_address(request.client.host) if request.client else None
    except ValueError:
        return False
    return peer is not None and any(peer in proxy.network for proxy in settings.trusted_proxy_ips)


def _login_client(request: Request) -> str:
    peer = request.client.host if request.client else 'unknown'
    client = peer
    if trusted_login_proxy(request):
        forwarded = request.headers.get('x-forwarded-for')
        hops = (forwarded.split(',') if forwarded else [request.headers.get('x-real-ip', '')])
        if len(hops) >= settings.trusted_proxy_hops:
            try:
                client = str(ipaddress.ip_address(hops[-settings.trusted_proxy_hops].strip())).partition('%')[0]
            except ValueError:
                client = peer
    return client


def enforce_login_rate_limit(request: Request) -> None:
    rate_limiter.check(f'login:{_login_client(request)}')


def enforce_exchange_rate_limit(request: Request) -> None:
    rate_limiter.check(f'exchange:{_login_client(request)}')


def enforce_unknown_technical_token_limit(request: Request) -> None:
    """Budget per client IP for `wti_` tokens that still have to be checked at
    Weave-Ingest for the first time (app/services/technical_identity.py)."""
    rate_limiter.check(f'technical:{_login_client(request)}')


def enforce_rate_limit(
    request: Request, user: User = Depends(get_credential_user), db: Session = Depends(get_db)
) -> User:
    """FastAPI dependency combining authentication with per-user rate
    limiting, in four steps:

    1. `get_credential_user` (app/core/auth.py) resolves the credential to
       its User with every local check applied -- an unauthenticated,
       expired or disabled caller is rejected here and never burns budget
       it has no user to charge.
    2. The shared `rate_limiter` charges that user id, for a technical
       identity against its own limit if it has one. What is left goes out
       as `X-RateLimit-*` headers with whatever the request is answered
       (app/core/request_id.py); a 429 carries its own.
    3. `authorize_technical_route` refuses a technical identity on a route
       its scopes do not cover. After the charge, so refused calls count too.
    4. Only then `refresh_credential_user` runs the Weave-Ingest identity
       refresh (an outbound HTTP call per request) and rejects an account
       Ingest no longer knows. Before this order, a throttled caller still
       triggered that call on every rejected request, so the limit did not
       protect Weave-Ingest at all.

    FastAPI caches dependencies per request, so a route that also lists
    this in its router's `dependencies` (app/api/bots.py) is charged once.
    Routes that need both auth and rate limiting declare only this one
    dependency (see app/api/conversations.py, app/api/bots.py,
    app/api/chat.py).
    """
    # `get_credential_user` has given its database connection back: the limiter
    # takes one of its own.
    budget = rate_limiter.check(
        str(user.id), limit=None if user.technical is None else user.technical.rate_limit_per_minute
    )
    if budget is not None:
        setattr(request.state, RATE_LIMIT_HEADERS_KEY, budget.headers())
    authorize_technical_route(request, user)
    return refresh_credential_user(db, user)
