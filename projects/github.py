"""Bounded, unauthenticated transport for the public GitHub API."""

from __future__ import annotations

from http.client import HTTPException, HTTPSConnection
from time import monotonic
from typing import Protocol
from urllib.parse import urlsplit

API_HOST = "api.github.com"
API_ORIGIN = f"https://{API_HOST}"


class SourceError(ValueError):
    """Project source verification failed with a stable, non-sensitive reason."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class GitHubTransport(Protocol):
    def __call__(self, url: str, *, max_bytes: int, timeout: float) -> bytes: ...


def fetch_github(url: str, *, max_bytes: int, timeout: float) -> bytes:
    """Make a direct HTTPS GET without redirects, credential lookup, or proxies."""
    target = urlsplit(url)
    if target.scheme != "https" or target.netloc != API_HOST or target.fragment:
        raise SourceError("invalid_api_url")
    path = target.path + (f"?{target.query}" if target.query else "")
    deadline = monotonic() + timeout
    conn = HTTPSConnection(API_HOST, timeout=timeout)
    try:
        conn.request(
            "GET",
            path,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "Orrery",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with conn.getresponse() as response:
            if response.status != 200:
                raise SourceError(
                    "github_not_found" if response.status == 404 else "github_request_failed"
                )
            body = bytearray()
            while len(body) <= max_bytes:
                if monotonic() >= deadline:
                    raise SourceError("github_timeout")
                chunk = response.read1(min(16_384, max_bytes + 1 - len(body)))
                if monotonic() >= deadline:
                    raise SourceError("github_timeout")
                if not chunk:
                    if response.length:
                        raise SourceError("github_request_failed")
                    return bytes(body)
                body.extend(chunk)
            raise SourceError("github_response_too_large")
    except TimeoutError as exc:
        raise SourceError("github_timeout") from exc
    except (HTTPException, OSError) as exc:
        raise SourceError("github_request_failed") from exc
    finally:
        conn.close()
