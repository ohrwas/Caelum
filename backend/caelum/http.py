"""One HTTP session with timeouts, retries and a small time-based cache.

Every outside call goes through `Http.get_json` or `Http.get_text` so a slow
provider can never hang the scanner and repeated questions inside a minute
cost nothing. Retries use urllib3's Retry; caching uses cachetools.
"""

import json
import threading
from typing import Any

import requests
from cachetools import TTLCache
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from caelum import __version__


class ProviderError(RuntimeError):
    """An outside data provider failed or returned something unusable."""


class Http:
    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        # Retry respects the server's Retry-After header on 429 responses.
        retry = Retry(total=5, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET",))
        adapter = HTTPAdapter(max_retries=retry, pool_connections=32, pool_maxsize=32)
        self.session.mount("https://", adapter)
        self.session.headers.update({"User-Agent": f"caelum/{__version__} (read-only weather market research)"})
        self._caches: dict[float, TTLCache] = {}
        self._lock = threading.Lock()
        # Free services rate-limit bursts; cap parallel requests per host.
        self._host_slots = {
            "mesonet.agron.iastate.edu": threading.Semaphore(2),
            "external-api.kalshi.com": threading.Semaphore(5),
        }

    def get_text(self, url: str, params: dict | None = None, ttl: float = 0) -> str:
        key = url + "?" + json.dumps(params or {}, sort_keys=True)
        cache = self._cache_for(ttl)
        if cache is not None:
            with self._lock:
                if key in cache:
                    return cache[key]
        host = url.split("/")[2]
        slot = self._host_slots.get(host)
        try:
            if slot:
                with slot:
                    response = self.session.get(url, params=params, timeout=self.timeout)
            else:
                response = self.session.get(url, params=params, timeout=self.timeout)
            response.raise_for_status()
        except requests.RequestException as error:
            raise ProviderError(f"{host}: {_short(error)}") from error
        if cache is not None:
            with self._lock:
                cache[key] = response.text
        return response.text

    def get_json(self, url: str, params: dict | None = None, ttl: float = 0) -> Any:
        text = self.get_text(url, params, ttl)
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


def _short(error: Exception) -> str:
    text = str(error)
    if "429" in text:
        return "rate limited (HTTP 429); try again in a minute"
    return text[:200]
