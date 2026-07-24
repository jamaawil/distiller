"""Readwise API v2 client. See CLAUDE.md §6 for the verified contracts.

Two independent rate-limit buckets (base 240/min, LIST endpoints 20/min),
enforced with token buckets rather than blind sleeps. 429 sleeps exactly the
server-given Retry-After; 5xx backs off with jitter for five attempts, then
raises — never substitutes a guessed delay for either.
"""

from __future__ import annotations

import os
import random
import time
from collections.abc import Iterator

import requests
import structlog
from dotenv import load_dotenv

load_dotenv()

log = structlog.get_logger()

BASE_URL = "https://readwise.io/api/v2"
MAX_5XX_ATTEMPTS = 5


class ReadwiseError(Exception):
    pass


class _TokenBucket:
    """Simple monotonic-clock token bucket. `take()` blocks until a token is
    available rather than sleeping a fixed amount, so bursts under the
    average rate don't wait at all."""

    def __init__(self, rate_per_min: float):
        self.capacity = rate_per_min
        self.tokens = rate_per_min
        self.rate_per_sec = rate_per_min / 60.0
        self.last = time.monotonic()

    def take(self, n: float = 1.0) -> None:
        while True:
            now = time.monotonic()
            elapsed = now - self.last
            self.last = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate_per_sec)
            if self.tokens >= n:
                self.tokens -= n
                return
            time.sleep((n - self.tokens) / self.rate_per_sec)


class Readwise:
    def __init__(self, token: str | None = None):
        self.token = token or os.environ.get("READWISE_TOKEN")
        if not self.token:
            raise ReadwiseError("READWISE_TOKEN is not set")
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Token {self.token}"
        self._general_bucket = _TokenBucket(240)
        self._list_bucket = _TokenBucket(20)

    def _request(self, method: str, path_or_url: str, *, is_list: bool = False, **kwargs):
        bucket = self._list_bucket if is_list else self._general_bucket
        bucket.take()

        url = path_or_url if path_or_url.startswith("http") else f"{BASE_URL}{path_or_url}"
        attempt = 0
        while True:
            resp = self._session.request(method, url, timeout=30, **kwargs)

            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", 1))
                log.warning("readwise.rate_limited", retry_after=retry_after, url=url)
                time.sleep(retry_after)
                continue

            if 500 <= resp.status_code < 600:
                attempt += 1
                if attempt > MAX_5XX_ATTEMPTS:
                    resp.raise_for_status()
                backoff = min(2**attempt + random.uniform(0, 1), 30)
                log.warning(
                    "readwise.5xx_retry", attempt=attempt, status=resp.status_code, url=url
                )
                time.sleep(backoff)
                continue

            return resp

    def auth(self) -> bool:
        """GET /auth/ — 204 means the token is valid."""
        resp = self._request("GET", "/auth/")
        return resp.status_code == 204

    def list_books(self, category: str | None = "books") -> list[dict]:
        """GET /books/, following pagination to exhaustion. LIST bucket."""
        books: list[dict] = []
        params: dict | None = {"category": category} if category else {}
        url = "/books/"
        while url:
            resp = self._request("GET", url, is_list=True, params=params)
            resp.raise_for_status()
            data = resp.json()
            books.extend(data.get("results", data if isinstance(data, list) else []))
            url = data.get("next")
            params = None  # 'next' is already a full URL with query params baked in
        return books

    def create_highlights(self, highlights: list[dict]) -> list[dict]:
        """POST /highlights/. Returns the book objects from the response,
        each carrying modified_highlights — the ids created or updated."""
        resp = self._request("POST", "/highlights/", json={"highlights": highlights})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else data.get("results", data)

    def export(self, updated_after: str | None = None) -> Iterator[dict]:
        """GET /export/, paginating on nextPageCursor until it's null.
        Each result from the API is a BOOK carrying a nested `highlights`
        list, not a flat highlight — this flattens it, merging in the
        book's id/title/author/category so callers get a self-contained
        highlight dict. updatedAfter, when given, is the ONLY place a
        timestamp watermark is safe to use against this API — see
        CLAUDE.md §1."""
        params: dict = {}
        if updated_after:
            params["updatedAfter"] = updated_after
        cursor = None
        while True:
            page_params = dict(params)
            if cursor:
                page_params["pageCursor"] = cursor
            resp = self._request("GET", "/export/", is_list=True, params=page_params)
            resp.raise_for_status()
            data = resp.json()
            for book in data.get("results", []):
                for highlight in book.get("highlights", []):
                    yield {
                        **highlight,
                        "book_id": book.get("user_book_id"),
                        "book_title": book.get("title"),
                        "book_author": book.get("author"),
                        "book_category": book.get("category"),
                    }
            cursor = data.get("nextPageCursor")
            if not cursor:
                break

    def add_tag(self, highlight_id: int, name: str) -> dict | None:
        resp = self._request("POST", f"/highlights/{highlight_id}/tags/", json={"name": name})
        if resp.status_code == 400 and "already exists" in resp.text:
            return None  # already tagged — idempotent no-op, not an error
        resp.raise_for_status()
        return resp.json()

    def remove_tag(self, highlight_id: int, tag_id: int) -> None:
        resp = self._request("DELETE", f"/highlights/{highlight_id}/tags/{tag_id}")
        if resp.status_code not in (200, 204):
            resp.raise_for_status()

    def list_tags(self, highlight_id: int) -> list[dict]:
        resp = self._request("GET", f"/highlights/{highlight_id}/tags")
        resp.raise_for_status()
        return resp.json()
