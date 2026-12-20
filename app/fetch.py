from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Dict, Optional
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .util import USER_AGENT, host_of


class FetchError(Exception):
    pass


class RobotsDisallowed(FetchError):
    pass


@dataclass
class Page:
    url: str
    status: int
    text: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    not_modified: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").lower()


def decode_body(content: bytes, content_type: str = "") -> str:
    head = content[:8192].decode("ascii", "ignore")
    candidates = []
    m = re.search(r'charset=["\']?([\w-]+)', content_type or "", re.I)
    if m:
        candidates.append(m.group(1))
    m = re.search(r'charset=["\']?([\w-]+)', head, re.I)
    if m:
        candidates.append(m.group(1))
    candidates += ["utf-8", "iso-8859-2"]
    for enc in candidates:
        try:
            return content.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return content.decode("utf-8", errors="replace")


class Fetcher:
    """Aszinkron HTTP kliens: domainenkénti rate limit, robots.txt, kondicionális GET."""

    def __init__(
        self,
        concurrency: int = 8,
        per_host_interval: float = 1.0,
        timeout: float = 25.0,
        max_bytes: int = 5 * 1024 * 1024,
        respect_robots: bool = True,
        user_agent: str = USER_AGENT,
    ) -> None:
        self.concurrency = max(1, concurrency)
        self.per_host_interval = max(0.0, per_host_interval)
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.respect_robots = respect_robots
        self.user_agent = user_agent
        self._sem = asyncio.Semaphore(self.concurrency)
        self._host_locks: Dict[str, asyncio.Lock] = {}
        self._last_start: Dict[str, float] = {}
        self._robots: Dict[str, tuple] = {}
        self._robots_locks: Dict[str, asyncio.Lock] = {}
        self._client: Optional[httpx.AsyncClient] = None
        self.request_count = 0

    async def __aenter__(self) -> "Fetcher":
        self._client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(self.timeout, connect=10.0),
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "hu-HU,hu;q=0.9,en;q=0.7",
            },
            limits=httpx.Limits(max_connections=self.concurrency * 2, max_keepalive_connections=20),
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("Fetcher használat előtt `async with Fetcher(...)` kell")
        return self._client

    async def _throttle(self, host: str) -> None:
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            wait = self.per_host_interval - (now - self._last_start.get(host, 0.0))
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_start[host] = time.monotonic()

    async def robots_allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return True
        host = parts.netloc.lower()
        now = time.monotonic()
        cached = self._robots.get(host)
        if cached and now - cached[1] < 3600:
            return cached[0].can_fetch(self.user_agent, url)
        lock = self._robots_locks.setdefault(host, asyncio.Lock())
        async with lock:
            cached = self._robots.get(host)
            if cached and time.monotonic() - cached[1] < 3600:
                return cached[0].can_fetch(self.user_agent, url)
            parser = RobotFileParser()
            parser.set_url(f"{parts.scheme}://{host}/robots.txt")
            try:
                client = self._get_client()
                resp = await client.get(parser.url, timeout=10.0)
                if resp.status_code == 200:
                    parser.parse(resp.text.splitlines())
                else:
                    parser.parse([])
            except Exception:
                parser.parse([])  # ha a robots.txt nem érhető el, engedünk
            self._robots[host] = (parser, time.monotonic())
            return parser.can_fetch(self.user_agent, url)

    async def get(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> Page:
        if not await self.robots_allowed(url):
            raise RobotsDisallowed(f"robots.txt tiltja: {url}")
        req_headers = dict(headers or {})
        if etag:
            req_headers["If-None-Match"] = etag
        if last_modified:
            req_headers["If-Modified-Since"] = last_modified
        host = host_of(url)
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            await self._throttle(host)
            try:
                async with self._sem:
                    self.request_count += 1
                    client = self._get_client()
                    async with client.stream("GET", url, headers=req_headers) as resp:
                        if resp.status_code == 304:
                            return Page(url=str(resp.url), status=304, headers={k.lower(): v for k, v in resp.headers.items()}, not_modified=True)
                        chunks = []
                        size = 0
                        async for chunk in resp.aiter_bytes():
                            chunks.append(chunk)
                            size += len(chunk)
                            if size >= self.max_bytes:
                                break
                        body = b"".join(chunks)[: self.max_bytes]
                        hdrs = {k.lower(): v for k, v in resp.headers.items()}
                        text = decode_body(body, hdrs.get("content-type", ""))
                        page = Page(url=str(resp.url), status=resp.status_code, text=text, headers=hdrs)
                if page.status in (429, 500, 502, 503, 504) and attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                return page
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
        raise FetchError(f"{type(last_exc).__name__}: {last_exc}") from last_exc

    async def fetch_ok(self, url: str, **kwargs) -> Page:
        page = await self.get(url, **kwargs)
        if page.status == 304:
            return page
        if not page.ok:
            raise FetchError(f"HTTP {page.status}: {url}")
        return page
