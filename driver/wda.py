"""Small WDA transport. No Appium server and no mutation retry policy."""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse

import httpx


class WDAError(RuntimeError):
    def __init__(self, message: str, *, uncertain: bool = False, session_lost: bool = False):
        super().__init__(message)
        self.uncertain = uncertain
        self.session_lost = session_lost


def canonical_wda_endpoint(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port
    if parsed.scheme != "http" or host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("WDA must use an operator-controlled loopback HTTP endpoint")
    if (
        parsed.username is not None or parsed.password is not None
        or parsed.path not in {"", "/"} or parsed.params or "?" in url or "#" in url
        or port == 0
    ):
        raise ValueError("WDA URL must name the loopback HTTP root and valid port")
    address = "[::1]" if host == "::1" else "127.0.0.1"
    return f"http://{address}:{port or 80}"


class WDAClient:
    def __init__(self, url: str, *, timeout: float = 15, transport=None):
        self.http = httpx.AsyncClient(
            base_url=canonical_wda_endpoint(url), timeout=timeout, transport=transport, trust_env=False
        )
        self.session_id = ""
        self.reported_session_id = ""
        self._session_lock = asyncio.Lock()

    async def request(
        self,
        method: str,
        path: str,
        body=None,
        *,
        session: bool = True,
        timeout: float | None = None,
        expected_session: str | None = None,
    ):
        request_session = ""
        if session:
            if expected_session is None:
                request_session = await self.ensure_session()
            elif not expected_session or expected_session != self.session_id:
                raise WDAError("WDA session changed; capture a fresh frame", session_lost=True)
            else:
                request_session = expected_session
            path = f"/session/{request_session}{path}"
        kwargs = {"json": body} if body is not None else {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            response = await self.http.request(method, path, **kwargs)
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise WDAError(
                f"WDA {method} {path.split('?')[0]} failed: {type(exc).__name__}",
                uncertain=method != "GET",
            ) from exc
        if not isinstance(data, dict):
            raise WDAError("WDA response must be an object", uncertain=method != "GET")
        value = data.get("value", data)
        code = value.get("error") if isinstance(value, dict) else None
        if code == "invalid session id" or data.get("status") == 6:
            if self.session_id == request_session:
                self.session_id = ""
            raise WDAError("WDA error: invalid session id", session_lost=True)
        if path == "/status" and response.is_success and not code:
            self.reported_session_id = str(data.get("sessionId") or "")
            if "sessionId" in data and self.session_id != self.reported_session_id:
                self.session_id = ""
        if request_session and method != "DELETE" and "sessionId" in data:
            if str(data["sessionId"] or "") != request_session:
                if self.session_id == request_session:
                    self.session_id = ""
                raise WDAError(
                    "WDA session changed during request",
                    uncertain=method != "GET",
                    session_lost=True,
                )
        if code or not response.is_success:
            reason = code or f"HTTP {response.status_code}"
            raise WDAError(
                f"WDA error: {reason}",
                uncertain=method != "GET" and (not code or response.is_server_error),
            )
        if data.get("status", 0) not in (0, None):
            raise WDAError(f"WDA status: {data['status']}", uncertain=method != "GET")
        return value

    async def ensure_session(self):
        async with self._session_lock:
            if not self.session_id:
                await self.status()
                if self.reported_session_id:
                    raise WDAError("WDA already has an external session; use an exclusive endpoint")
                value = await self.request(
                    "POST",
                    "/session",
                    {"capabilities": {"alwaysMatch": {}, "firstMatch": [{}]}},
                    session=False,
                )
                self.session_id = (
                    str(value.get("sessionId") or "") if isinstance(value, dict) else ""
                )
                if not self.session_id:
                    raise WDAError("WDA session response has no sessionId", uncertain=True)
            return self.session_id

    async def status(self):
        return await self.request("GET", "/status", session=False, timeout=3)

    async def close(self):
        try:
            await self.release_session()
        finally:
            await self.http.aclose()

    async def release_session(self):
        async with self._session_lock:
            try:
                if self.session_id:
                    await self.request("DELETE", "", expected_session=self.session_id, timeout=3)
            except WDAError as exc:
                if not exc.session_lost:
                    raise
            finally:
                self.session_id = ""
