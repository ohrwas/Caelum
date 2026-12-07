"""One HTTP session with timeouts, retries and a small time-based cache.

Every outside call goes through `Http.get_json` or `Http.get_text` so a slow
provider can never hang the scanner and repeated questions inside a minute
cost nothing. Retries use urllib3's Retry; caching uses cachetools.
"""

import hashlib
import json
import threading
import time as clock
from pathlib import Path
from typing import Any

import requests
from cachetools import TTLCache
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from caelum import __version__


class ProviderError(RuntimeError):
    """An outside data provider failed or returned something unusable."""


class Http:
    def __init__(self, timeout: float = 20.0, cache_dir: Path | None = None) -> None:
        self.timeout = timeout
        self.cache_dir = cache_dir
        self.session = requests.Session()
        # Retry respects the server's Retry-After header on 429 responses.
        # Short exponential backoff for transient errors. Retry-After is NOT obeyed: a daily-quota
        # 429 asks for hours, and silently sleeping that long looks like a hang. The final 429 is
        # turned into a clear error instead (see get_text).
        retry = Retry(total=4, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET", "POST"),
                      respect_retry_after_header=False, raise_on_status=False)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=32, pool_maxsize=32)
        self.session.mount("https://", adapter)
        self.session.headers.update({"User-Agent": f"caelum/{__version__} (read-only weather market research)"})
        self._caches: dict[float, TTLCache] = {}
        self._lock = threading.Lock()
        # Free services rate-limit bursts; cap parallel requests per host.
        self._host_slots = {
            "mesonet.agron.iastate.edu": threading.Semaphore(2),
            "external-api.kalshi.com": threading.Semaphore(5),
            "gamma-api.polymarket.com": threading.Semaphore(6),
            "clob.polymarket.com": threading.Semaphore(6),
        }

    def get_text(self, url: str, params: dict | None = None, ttl: float = 0, disk_ttl: float = 0) -> str:
        """GET text. `ttl` caches in memory; `disk_ttl` also caches on disk (for large history downloads)."""
        key = url + "?" + json.dumps(params or {}, sort_keys=True)
        disk = self._disk_path(key) if disk_ttl and self.cache_dir else None
        if disk is not None and disk.exists() and clock.time() - disk.stat().st_mtime < disk_ttl:
            return disk.read_text()
        cache = self._cache_for(ttl)
        if cache is not None:
            with self._lock:
                if key in cache:
                    return cache[key]
        host = url.split("/")[2]
        slot = self._host_slots.get(host)
        try:
            for attempt in range(3):
                if slot:
                    with slot:
                        response = self.session.get(url, params=params, timeout=self.timeout)
                else:
                    response = self.session.get(url, params=params, timeout=self.timeout)
                wait = _short_wait(response)
                if wait is None or attempt == 2:
                    break
                clock.sleep(wait)  # per-minute limits clear quickly; daily limits fail fast below
            if response.status_code == 429:
                raise ProviderError(f"{host}: {_rate_limit_message(response)}")
            response.raise_for_status()
        except requests.RequestException as error:
            raise ProviderError(f"{host}: {_short(error)}") from error
        if cache is not None:
            with self._lock:
                cache[key] = response.text
        if disk is not None and not response.text.startswith("Too many requests"):
            disk.parent.mkdir(parents=True, exist_ok=True)
            disk.write_text(response.text)
        return response.text

    def _disk_path(self, key: str) -> Path:
        return self.cache_dir / "http" / (hashlib.sha1(key.encode()).hexdigest() + ".txt")

    def forget(self, url: str, params: dict | None = None) -> None:
        """Drop a cached response (e.g. a rate-limit page that came back with HTTP 200)."""
        key = url + "?" + json.dumps(params or {}, sort_keys=True)
        with self._lock:
            for cache in self._caches.values():
                cache.pop(key, None)
        if self.cache_dir:
            self._disk_path(key).unlink(missing_ok=True)

    def get_json(self, url: str, params: dict | None = None, ttl: float = 0, disk_ttl: float = 0) -> Any:
        text = self.get_text(url, params, ttl, disk_ttl)
        try:
            return json.loads(text)
        except ValueError as error:
            raise ProviderError(f"{url.split('/')[2]} returned invalid JSON") from error

    def _cache_for(self, ttl: float) -> TTLCache | None:
        if not ttl:
            return None
        with self._lock:
            if ttl not in self._caches:
                self._caches[ttl] = TTLCache(maxsize=512, ttl=ttl)
            return self._caches[ttl]


def _short_wait(response) -> float | None:
    """Seconds to wait before retrying a 429 that clears within ~1.5 minutes, else None."""
    if response.status_code != 429:
        return None
    try:
        after = float(response.headers.get("Retry-After", "nan"))
    except ValueError:
        after = float("nan")
    text = response.text[:200].lower()
    if after == after and after <= 90:
        return after + 1
    if "minutely" in text or "too many requests" in text:
        return 61 if "minutely" in text else 15
    return None


def _rate_limit_message(response) -> str:
    reason = ""
    try:
        reason = response.json().get("reason", "")
    except ValueError:
        reason = response.text[:120]
    reset = response.headers.get("X-RateLimit-Reset")
    when = ""
    if reset:
        from datetime import datetime, timezone

        try:
            when = f"; resets {datetime.fromtimestamp(float(reset), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
        except (ValueError, OverflowError):
            pass
    return f"rate limited ({reason or 'HTTP 429'}){when}"


def _short(error: Exception) -> str:
    text = str(error)
    if "429" in text:
        return "rate limited (HTTP 429); try again in a minute"
    return text[:200]
