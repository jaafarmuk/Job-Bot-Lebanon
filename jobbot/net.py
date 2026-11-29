"""Shared async HTTP client with retries, per-host politeness and a global concurrency cap.

It also keeps track, per source, of what went wrong so the health report can say *why* a source failed:
  - "blocked": the site answered with a bot-protection challenge (Cloudflare, AWS WAF...). We don't try to get
    around these; the source is simply reported as blocked.
  - hosts that keep timing out are skipped for the rest of the run, so one dead site can't eat the time budget.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import random
from collections import defaultdict
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

log = logging.getLogger("jobbot.net")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

# Hosts that answer bursts of requests with "429 Too Many Requests": one request at a time, spaced out.
# {host: (simultaneous requests, minimum seconds between requests)}
PACED_HOSTS = {
    "www.linkedin.com": (1, 1.2),
    "apply.workable.com": (1, 1.0),
}

# Name of the source currently being collected (set by main.gather_all); used to attribute errors.
CURRENT_SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar("jobbot_source", default="")

DEAD_HOST_AFTER = 2   # consecutive failed requests (after retries) with timeouts/connection errors


def is_challenge(r: httpx.Response) -> bool:
    """True if the response is a bot-protection challenge page rather than real content."""
    h = r.headers
    if h.get("cf-mitigated", "").lower() == "challenge" or "x-amzn-waf-action" in h:
        return True
    if r.status_code == 202 and not r.content:
        return True   # AWS WAF / Akamai "accepted, now run this JavaScript" with an empty body
    if r.status_code == 999:
        return True   # LinkedIn's "request denied" for automated readers
    if r.status_code == 200 and len(r.content) < 20000 and "TSPD" in r.text and "bobcmn" in r.text:
        return True   # F5 BIG-IP bot defence: a small JavaScript page instead of the real one
    if r.status_code in (403, 429, 503) and "cloudflare" in h.get("server", "").lower():
        head = r.text[:6000].lower()
        return any(m in head for m in ("just a moment", "cf-chl", "attention required", "cf-browser-verification",
                                       "cloudflare ray id", "challenge-platform"))
    return False


def _host_group(host: str) -> str:
    return "myworkdayjobs.com" if host.endswith(".myworkdayjobs.com") else host


class Fetcher:
    def __init__(self, concurrency: int = 20, per_host: int = 4, timeout: float = 25.0,
                 insecure_ssl_fallback: bool = True):
        self._global = asyncio.Semaphore(concurrency)
        self._per_host: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(per_host))
        for h, (n, _) in PACED_HOSTS.items():
            self._per_host[h] = asyncio.Semaphore(n)
        # Workday rate-limits per client across all of its tenants, so every *.myworkdayjobs.com shares one limit.
        self._per_host["myworkdayjobs.com"] = asyncio.Semaphore(2)
        self.timeout = timeout
        self.client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
            http2=False,
        )
        self._insecure: Optional[httpx.AsyncClient] = None
        self.insecure_ssl_fallback = insecure_ssl_fallback
        self.errors: dict[str, str] = {}
        self.source_errors: dict[str, dict[str, str]] = defaultdict(dict)
        self.blocked_sources: set[str] = set()
        self.blocked_hosts: set[str] = set()
        self._host_fails: dict[str, int] = defaultdict(int)

    async def close(self) -> None:
        await self.client.aclose()
        if self._insecure is not None:
            await self._insecure.aclose()

    def _err(self, url: str, msg: str) -> None:
        self.errors[url] = msg
        src = CURRENT_SOURCE.get()
        if src:
            errs = self.source_errors[src]
            if len(errs) < 5:
                errs[url] = msg

    def dead_hosts(self) -> list[str]:
        return sorted(h for h, n in self._host_fails.items() if n >= DEAD_HOST_AFTER)

    async def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        try:
            return await self.client.request(method, url, **kw)
        except httpx.ConnectError as e:
            # Some Lebanese sites serve an incomplete certificate chain. These are public, read-only job pages,
            # so retry once without verification rather than lose the company entirely.
            if self.insecure_ssl_fallback and "CERTIFICATE_VERIFY_FAILED" in str(e):
                if self._insecure is None:
                    self._insecure = httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, verify=False,
                                                       headers=dict(self.client.headers))
                return await self._insecure.request(method, url, **kw)
            raise

    async def request(
        self,
        method: str,
        url: str,
        *,
        retries: int = 2,
        quiet_404: bool = False,
        **kw: Any,
    ) -> Optional[httpx.Response]:
        host = urlparse(url).netloc
        if host in self.blocked_hosts:
            self._err(url, "blocked (bot protection)")
            self.blocked_sources.add(CURRENT_SOURCE.get())
            return None
        if self._host_fails[host] >= DEAD_HOST_AFTER:
            self._err(url, "skipped: host kept timing out this run")
            return None
        delay = 1.5
        for attempt in range(retries + 1):
            try:
                async with self._global, self._per_host[_host_group(host)]:
                    if host in PACED_HOSTS:
                        await asyncio.sleep(PACED_HOSTS[host][1] + random.random() * 0.5)
                    r = await self._send(method, url, **kw)
                if is_challenge(r):
                    self.blocked_hosts.add(host)
                    self.blocked_sources.add(CURRENT_SOURCE.get())
                    self._err(url, f"blocked (bot protection, HTTP {r.status_code})")
                    return None
                if r.status_code == 429 or r.status_code >= 500:
                    if r.status_code == 429:
                        try:
                            delay = max(delay, min(float(r.headers.get("retry-after", 0)), 30.0))
                        except ValueError:
                            pass
                    raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                self._host_fails[host] = 0
                if r.status_code >= 400:
                    if not (quiet_404 and r.status_code in (404, 410)):
                        self._err(url, f"HTTP {r.status_code}")
                    return None
                return r
            except (httpx.HTTPError, asyncio.TimeoutError) as e:
                if attempt == retries:
                    self._err(url, f"{type(e).__name__}: {e}"[:200])
                    if isinstance(e, (httpx.TimeoutException, httpx.ConnectError, asyncio.TimeoutError)):
                        self._host_fails[host] += 1
                    log.debug("fetch failed %s: %s", url, e)
                    return None
                await asyncio.sleep(delay + random.random())
                delay *= 2
        return None

    async def get_json(self, url: str, **kw: Any) -> Any:
        headers = {"Accept": "application/json", **kw.pop("headers", {})}
        r = await self.request("GET", url, headers=headers, **kw)
        if r is None:
            return None
        try:
            return r.json()
        except ValueError:
            self._err(url, "invalid JSON")
            return None

    async def get_text(self, url: str, **kw: Any) -> Optional[str]:
        r = await self.request("GET", url, **kw)
        return r.text if r is not None else None
