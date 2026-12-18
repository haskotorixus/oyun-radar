"""Shared HTTP client: timeouts and retries with growing waits.

Every source talks to its API through `make_client()` and `request_with_retry()`.
Run the program as a module (`python -m radar.collect`); this file is imported as
`radar.http` and does not replace Python's own `http` package.
"""

import email.utils
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

log = logging.getLogger(__name__)

USER_AGENT = "oyun-radar/0.1 (personal research tool)"

# 429 = too many requests; 5xx = temporary server trouble. Other errors are not retried.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

# Never wait longer than this between two attempts, whatever the server asks for.
MAX_WAIT_SECONDS = 60.0


def make_client(config: dict[str, Any]) -> httpx.Client:
    """Create an HTTP client with the timeout from config.toml ([http] section)."""
    return httpx.Client(
        timeout=config["http"]["timeout_seconds"],
        headers={"User-Agent": USER_AGENT},
    )


class Pacer:
    """Keeps requests at least `interval` seconds apart (no pause before the first one).

    It sleeps the full interval before every request but the first, so the gap is never
    shorter than `interval`, whatever the response time.
    """

    def __init__(self, interval: float, sleep: Callable[[float], None] = time.sleep) -> None:
        self._interval = interval
        self._sleep = sleep
        self._first = True

    def wait(self) -> None:
        if not self._first:
            self._sleep(self._interval)
        self._first = False


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request. On 429, 5xx or a network error, wait and try again.

    Waits grow as 1, 2, 4... seconds, unless the server says how long to wait.
    After `max_retries` retries the last response is returned (or the network error raised).
    The response is returned whatever its status: the caller calls `raise_for_status()`.
    """
    attempt = 0
    while True:
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            if attempt >= max_retries:
                raise
            wait = _backoff_seconds(attempt)
            log.warning(
                "%s %s failed (%s); retry %d/%d in %.0f s",
                method, _safe_url(url), type(exc).__name__, attempt + 1, max_retries, wait,
            )
        else:
            if response.status_code not in RETRY_STATUSES or attempt >= max_retries:
                return response
            wait = _wait_seconds(response, attempt)
            log.warning(
                "%s %s returned %d; retry %d/%d in %.0f s",
                method, _safe_url(url), response.status_code, attempt + 1, max_retries, wait,
            )
        sleep(wait)
        attempt += 1


def _backoff_seconds(attempt: int) -> float:
    """1, 2, 4, 8... seconds for attempt 0, 1, 2, 3..."""
    return min(2.0**attempt, MAX_WAIT_SECONDS)


def _wait_seconds(response: httpx.Response, attempt: int) -> float:
    """How long to wait before retrying this response.

    Uses `Retry-After` (seconds or an HTTP date) or `Ratelimit-Reset` (Unix time, Twitch)
    when present; otherwise the normal growing backoff.
    """
    server_wait = parse_retry_after(response.headers.get("Retry-After"))
    if server_wait is None:
        server_wait = seconds_until_epoch(response.headers.get("Ratelimit-Reset"))
    if server_wait is None:
        return _backoff_seconds(attempt)
    # +1 s margin so we do not arrive a moment before the limit resets.
    return min(max(server_wait, 0.0) + 1.0, MAX_WAIT_SECONDS)


def parse_retry_after(value: str | None) -> float | None:
    """Turn a `Retry-After` header (seconds or HTTP date) into seconds from now."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return moment.timestamp() - time.time()


def seconds_until_epoch(value: str | None) -> float | None:
    """Turn a Unix timestamp header (e.g. Twitch `Ratelimit-Reset`) into seconds from now."""
    if not value:
        return None
    try:
        return float(value) - time.time()
    except ValueError:
        return None


def _safe_url(url: str) -> str:
    """URL without its query string, for logs (keeps parameters out of log files)."""
    return url.split("?", 1)[0]
