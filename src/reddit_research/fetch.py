"""Polite, zero-cost fetcher for public Reddit archives via Arctic Shift.

How pagination works:
We walk backwards in time (`sort=desc`) using the `before` Unix timestamp
cursor. Each record is anonymised (`author` -> `author_hash`) BEFORE it is
written to disk as JSONL, so real Reddit usernames never touch storage.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings, hash_author


@dataclass
class FetchResult:
    subreddit: str
    kind: str
    output_path: Path
    fetched_count: int
    oldest_utc: int | None
    newest_utc: int | None


def _http_get_json(url: str, settings: Settings) -> dict[str, Any]:
    """Fetch JSON from Arctic Shift with polite retry + exponential backoff."""
    last_err: Exception | None = None
    current_url = url
    for attempt in range(settings.max_retries):
        req = urllib.request.Request(
            current_url,
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=settings.request_timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            last_err = err
            # 422 (Arctic Shift timeout/slow down), 429 (rate limit), 5xx (transient)
            if err.code in {422, 429, 500, 502, 503, 504}:
                # On repeated 422 timeouts, halve page size to lighten server query load
                if err.code == 422 and attempt >= 1 and "limit=100" in current_url:
                    current_url = current_url.replace("limit=100", "limit=50")
                wait = min(35.0, 3.0 * (2**attempt))
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
            wait = min(35.0, 3.0 * (2**attempt))
            time.sleep(wait)
    raise RuntimeError(f"Failed to fetch {current_url} after {settings.max_retries} attempts: {last_err}")


def _sanitize_post(raw: dict[str, Any], subreddit: str, salt: str) -> dict[str, Any]:
    """Keep only fields needed for research and hash the username immediately."""
    return {
        "id": str(raw.get("id", "")),
        "subreddit": str(raw.get("subreddit", subreddit)).lower(),
        "author_hash": hash_author(raw.get("author"), salt=salt),
        "created_utc": int(raw.get("created_utc") or 0),
        "title": str(raw.get("title") or ""),
        "selftext": str(raw.get("selftext") or ""),
        "score": int(raw.get("score") or 0),
        "num_comments": int(raw.get("num_comments") or 0),
    }


def _sanitize_comment(raw: dict[str, Any], subreddit: str, salt: str) -> dict[str, Any]:
    """Keep only fields needed for research and hash the username immediately."""
    link_id = str(raw.get("link_id") or "")
    if link_id.startswith("t3_"):
        link_id = link_id[3:]
    return {
        "id": str(raw.get("id", "")),
        "subreddit": str(raw.get("subreddit", subreddit)).lower(),
        "link_id": link_id,
        "parent_id": str(raw.get("parent_id") or ""),
        "author_hash": hash_author(raw.get("author"), salt=salt),
        "created_utc": int(raw.get("created_utc") or 0),
        "body": str(raw.get("body") or ""),
        "score": int(raw.get("score") or 0),
    }


def fetch_kind(
    subreddit: str,
    kind: str,
    settings: Settings,
    *,
    after_utc: int | None = None,
    before_utc: int | None = None,
    max_items: int | None = None,
    append: bool = False,
) -> FetchResult:
    """Download posts or comments for a subreddit from Arctic Shift into JSONL.

    Args:
        subreddit: Subreddit name without `r/` prefix (e.g. `biohacking`).
        kind: Either `"posts"` or `"comments"`.
        settings: Pipeline settings.
        after_utc: Optional earliest Unix timestamp (inclusive).
        before_utc: Optional latest Unix timestamp (exclusive cursor).
        max_items: Safety cap for pilots; set to None for full backfill.
        append: If True, append to existing JSONL instead of overwriting.
    """
    if kind not in {"posts", "comments"}:
        raise ValueError(f"kind must be 'posts' or 'comments', got {kind!r}")

    settings.ensure_dirs()
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    out_dir = settings.raw_dir / sub_clean
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{kind}.jsonl"

    cursor_before = before_utc
    seen_ids: set[str] = set()
    fetched = 0
    oldest_utc: int | None = None
    newest_utc: int | None = None

    mode = "a" if append else "w"
    with out_path.open(mode, encoding="utf-8") as fh:
        while True:
            remaining = None if max_items is None else max_items - fetched
            if remaining is not None and remaining <= 0:
                break

            limit = settings.page_limit
            if remaining is not None:
                limit = min(limit, remaining)

            params: dict[str, Any] = {
                "subreddit": sub_clean,
                "limit": limit,
                "sort": "desc",
            }
            if after_utc is not None:
                params["after"] = after_utc
            if cursor_before is not None:
                params["before"] = cursor_before

            url = f"{settings.arctic_shift_base_url}/{kind}/search?{urllib.parse.urlencode(params)}"
            payload = _http_get_json(url, settings)
            items = payload.get("data") or []
            if not items:
                break

            page_oldest: int | None = None
            added_this_page = 0
            for raw in items:
                item_id = str(raw.get("id", ""))
                if not item_id or item_id in seen_ids:
                    continue
                seen_ids.add(item_id)

                clean = (
                    _sanitize_post(raw, sub_clean, settings.hash_salt)
                    if kind == "posts"
                    else _sanitize_comment(raw, sub_clean, settings.hash_salt)
                )
                ts = clean["created_utc"]
                if after_utc is not None and ts < after_utc:
                    continue

                fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
                fetched += 1
                added_this_page += 1
                if oldest_utc is None or ts < oldest_utc:
                    oldest_utc = ts
                if newest_utc is None or ts > newest_utc:
                    newest_utc = ts
                if page_oldest is None or ts < page_oldest:
                    page_oldest = ts

                if max_items is not None and fetched >= max_items:
                    break

            fh.flush()
            if added_this_page == 0 or page_oldest is None:
                break
            if len(items) < min(limit, 50):
                # Reached the end of available data for this time range
                break

            # Advance cursor backwards safely; avoid infinite loop on identical timestamps
            next_before = page_oldest
            if cursor_before is not None and next_before >= cursor_before:
                next_before = cursor_before - 1
            if after_utc is not None and next_before <= after_utc:
                break
            cursor_before = next_before

            time.sleep(settings.request_delay_seconds)

    return FetchResult(
        subreddit=sub_clean,
        kind=kind,
        output_path=out_path,
        fetched_count=fetched,
        oldest_utc=oldest_utc,
        newest_utc=newest_utc,
    )


def fetch_subreddit(
    subreddit: str,
    settings: Settings,
    *,
    days: int | None = 7,
    after_utc: int | None = None,
    before_utc: int | None = None,
    max_posts: int | None = 200,
    max_comments: int | None = 1000,
    append: bool = False,
) -> tuple[FetchResult, FetchResult]:
    """Fetch both posts and comments for a subreddit."""
    computed_after = after_utc
    if computed_after is None and days is not None:
        dt = datetime.now(timezone.utc) - timedelta(days=days)
        computed_after = int(dt.timestamp())

    posts_res = fetch_kind(
        subreddit,
        "posts",
        settings,
        after_utc=computed_after,
        before_utc=before_utc,
        max_items=max_posts,
        append=append,
    )
    comments_res = fetch_kind(
        subreddit,
        "comments",
        settings,
        after_utc=computed_after,
        before_utc=before_utc,
        max_items=max_comments,
        append=append,
    )
    return posts_res, comments_res
