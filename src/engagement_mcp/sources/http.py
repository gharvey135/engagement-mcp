"""Shared HTTP error mapping for the two REST sources."""

from __future__ import annotations

from typing import Any

import httpx

from engagement_mcp.resilience import AuthFailed, Malformed, NotFound, RateLimited, SourceError, TimedOut, Unavailable


def retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


async def send(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
    """Send a request and translate transport errors into SourceErrors."""
    try:
        return await client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        raise TimedOut(f"timed out talking to {client.base_url.host}") from exc
    except httpx.TransportError as exc:
        raise Unavailable(f"could not reach {client.base_url.host}: {type(exc).__name__}") from exc


def raise_for_status(response: httpx.Response, *, source: str, now: float) -> None:
    code = response.status_code
    if code < 400:
        return
    if code == 401:
        raise AuthFailed(f"{source} rejected the credential (401)")
    if code == 404:
        raise NotFound(f"{source} returned 404 for {response.request.url.path}")
    if code == 429:
        wait = retry_after_seconds(response) or 60.0
        raise RateLimited(f"{source} returned 429", retry_at=now + wait)
    if code >= 500:
        raise Unavailable(f"{source} returned {code}")
    if code == 403:
        raise AuthFailed(f"{source} refused the request (403); check the token's permissions")
    raise SourceError(f"{source} returned {code}")


def json_body(response: httpx.Response, *, source: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise Malformed(f"{source} returned a non-JSON body") from exc
