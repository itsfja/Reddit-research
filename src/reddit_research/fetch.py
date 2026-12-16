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


POST_FIELDS = "id,subreddit,author,created_utc,title,selftext,score,num_comments"
COMMENT_FIELDS = "id,subreddit,link_id,parent_id,author,created_utc,body,score"

LIMIT_LADDER: tuple[int, ...] = (100, 75, 50, 25, 10)
ADAPTIVE_HOLD_CLEAN_PAGES = 20
_LAST_USED_LIMIT: int | None = None


def _extract_limit(url: str) -> int | None:
    """Extract the integer `limit=` query parameter from a URL, if present."""
    parsed = urllib.parse.urlparse(url)
    vals = urllib.parse.parse_qs(parsed.query).get("limit")
    if not vals:
        return None
    try:
        return int(vals[0])
    except ValueError:
        return None


def _replace_limit(url: str, new_limit: int) -> str:
    """Return a copy of `url` with `limit=` updated to `new_limit`."""
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    updated = [(k, str(new_limit) if k == "limit" else v) for k, v in params]
    new_query = urllib.parse.urlencode(updated)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def _step_down_limit_value(current: int) -> int:
    """Return the next lower rung in LIMIT_LADDER (100 -> 75 -> 50 -> 25 -> 10)."""
    for rung in LIMIT_LADDER:
        if rung < current:
            return rung
    return LIMIT_LADDER[-1]


def _step_up_limit_value(current: int, max_limit: int) -> int:
    """Return the next higher rung in LIMIT_LADDER up to `max_limit`."""
    for rung in reversed(LIMIT_LADDER):
        if current < rung <= max_limit:
            return rung
    return min(max_limit, LIMIT_LADDER[0])


def _step_down_limit(url: str) -> str:
    """Lighten query load on HTTP 422 timeouts by stepping limit down 100 -> 75 -> 50 -> 25 -> 10."""
    cur = _extract_limit(url)
    if cur is None:
        return url
    nxt = _step_down_limit_value(cur)
    return _replace_limit(url, nxt) if nxt != cur else url


def _compute_retry_wait(headers: Any, attempt: int, *, status_code: int = 429) -> float:
    """Compute polite retry wait.

    Note: Arctic Shift includes `x-ratelimit-reset` on EVERY response (even 200 OK)
    as seconds remaining in the current minute. We only honor it on HTTP 429
    (true rate limit), and use shorter progressive backoff on HTTP 422 query timeouts.
    """
    exp_wait = min(45.0, 4.0 * (2**attempt)) if status_code == 422 else min(60.0, 5.0 * (2**attempt))
    if status_code == 429 and headers is not None:
        for hdr_name in ("x-ratelimit-reset", "retry-after"):
            raw = headers.get(hdr_name)
            if raw is not None:
                try:
                    hdr_sec = float(str(raw).strip())
                    if 0.0 < hdr_sec <= 120.0:
                        return max(exp_wait, min(90.0, hdr_sec + 2.0))
                except ValueError:
                    pass
    return exp_wait


def _http_get_json(url: str, settings: Settings) -> dict[str, Any]:
    """Fetch JSON from Arctic Shift with progressive limit step-down and clear busy logging."""
    global _LAST_USED_LIMIT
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
                _LAST_USED_LIMIT = _extract_limit(current_url)
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            last_err = err
            # 422 (Arctic Shift query timeout), 429 (rate limit), 5xx (transient)
            if err.code in {422, 429, 500, 502, 503, 504}:
                failed_limit = _extract_limit(current_url)
                if err.code == 422:
                    current_url = _step_down_limit(current_url)
                proposed_limit = _extract_limit(current_url)
                wait = _compute_retry_wait(err.headers, attempt, status_code=err.code)
                limit_info = (
                    f", limit {failed_limit} -> {proposed_limit}"
                    if failed_limit is not None and proposed_limit is not None
                    else ""
                )
                print(
                    f"    [Arctic Shift busy (HTTP {err.code}{limit_info}) — waiting {int(round(wait))}s "
                    f"before retry {attempt + 1}/{settings.max_retries}...]",
                    flush=True,
                )
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
            wait = min(60.0, 5.0 * (2**attempt))
            cur_lim = _extract_limit(current_url)
            limit_info = f", limit {cur_lim}" if cur_lim is not None else ""
            print(
                f"    [Network hiccup ({type(err).__name__}{limit_info}) — waiting {int(round(wait))}s "
                f"before retry {attempt + 1}/{settings.max_retries}...]",
                flush=True,
            )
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
    output_path: Path | None = None,
    resume: bool = False,
    progress_every: int = 0,
) -> FetchResult:
    """Download posts or comments for a subreddit from Arctic Shift into JSONL.

    Important Arctic Shift quirk handled here:
    When paginating backwards (`sort=desc`), we intentionally omit `after=` from
    the HTTP query string and filter `created_utc >= after_utc` client-side.
    Sending both `after=` and `before=` causes Arctic Shift's DB to time out
    (`HTTP 422`) on the final few minutes of a month whenever fewer than `limit`
    rows remain before `after_utc`.

    Args:
        subreddit: Subreddit name without `r/` prefix (e.g. `biohacking`).
        kind: Either `"posts"` or `"comments"`.
        settings: Pipeline settings.
        after_utc: Optional earliest Unix timestamp (inclusive), enforced client-side.
        before_utc: Optional latest Unix timestamp (cursor).
        max_items: Safety cap for pilots; set to None for full backfill.
        append: If True, append to existing JSONL instead of overwriting.
        output_path: Optional explicit output file path (used by monthly backfill).
        resume: If True and output_path exists, resume backwards from its oldest timestamp.
        progress_every: If > 0, print a live progress line every N newly fetched items.
    """
    if kind not in {"posts", "comments"}:
        raise ValueError(f"kind must be 'posts' or 'comments', got {kind!r}")

    settings.ensure_dirs()
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    if output_path is not None:
        out_path = output_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = settings.raw_dir / sub_clean
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{kind}.jsonl"

    cursor_before = before_utc
    seen_ids: set[str] = set()
    fetched = 0
    oldest_utc: int | None = None
    newest_utc: int | None = None

    # Support mid-month resume from an existing partial JSONL file
    if resume and out_path.exists():
        with out_path.open("r", encoding="utf-8") as existing_fh:
            for line in existing_fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rec_id = str(rec.get("id", ""))
                ts = int(rec.get("created_utc") or 0)
                if rec_id:
                    seen_ids.add(rec_id)
                fetched += 1
                if ts > 0:
                    if oldest_utc is None or ts < oldest_utc:
                        oldest_utc = ts
                    if newest_utc is None or ts > newest_utc:
                        newest_utc = ts
        if oldest_utc is not None and (cursor_before is None or oldest_utc < cursor_before):
            cursor_before = oldest_utc
        if progress_every > 0 and fetched > 0 and oldest_utc is not None:
            ts_str = datetime.fromtimestamp(oldest_utc, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            print(f"    resuming partial {kind}: {fetched:,} already saved (continuing before {ts_str})")

    next_progress_mark = ((fetched // progress_every) + 1) * progress_every if progress_every > 0 else 0
    adaptive_limit = settings.page_limit
    clean_pages_at_adaptive = 0
    mode = "a" if (append or resume) else "w"
    with out_path.open(mode, encoding="utf-8") as fh:
        while True:
            remaining = None if max_items is None else max_items - fetched
            if remaining is not None and remaining <= 0:
                break

            limit = adaptive_limit
            if remaining is not None:
                limit = min(limit, remaining)

            # Intentionally omit `after=` from the URL (see docstring) to avoid
            # Arctic Shift HTTP 422 timeouts on sparse tail windows, and pass `fields=`
            # to cut Arctic Shift serialization/bandwidth load ~5x.
            params: dict[str, Any] = {
                "subreddit": sub_clean,
                "limit": limit,
                "sort": "desc",
                "fields": POST_FIELDS if kind == "posts" else COMMENT_FIELDS,
            }
            if cursor_before is not None:
                params["before"] = cursor_before

            url = f"{settings.arctic_shift_base_url}/{kind}/search?{urllib.parse.urlencode(params)}"
            global _LAST_USED_LIMIT
            _LAST_USED_LIMIT = limit
            payload = _http_get_json(url, settings)

            # Adaptive page size: hold stepped-down limit for 20 clean pages before probing back up
            used_limit = _LAST_USED_LIMIT if _LAST_USED_LIMIT is not None else limit
            if used_limit < adaptive_limit:
                adaptive_limit = used_limit
                clean_pages_at_adaptive = 0
                print(
                    f"    [Adaptive page size: holding at limit={adaptive_limit} "
                    f"for {ADAPTIVE_HOLD_CLEAN_PAGES} clean pages]",
                    flush=True,
                )
            elif adaptive_limit < settings.page_limit:
                clean_pages_at_adaptive += 1
                if clean_pages_at_adaptive >= ADAPTIVE_HOLD_CLEAN_PAGES:
                    next_lim = _step_up_limit_value(adaptive_limit, settings.page_limit)
                    print(
                        f"    [Adaptive page size: {clean_pages_at_adaptive} clean pages at "
                        f"limit={adaptive_limit} — probing limit {adaptive_limit} -> {next_lim}]",
                        flush=True,
                    )
                    adaptive_limit = next_lim
                    clean_pages_at_adaptive = 0

            items = payload.get("data") or []
            if not items:
                break

            page_oldest: int | None = None
            raw_page_oldest: int | None = None
            added_this_page = 0
            hit_after_boundary = False

            for raw in items:
                ts_raw = int(raw.get("created_utc") or 0)
                if ts_raw > 0 and (raw_page_oldest is None or ts_raw < raw_page_oldest):
                    raw_page_oldest = ts_raw

                if after_utc is not None and ts_raw < after_utc:
                    hit_after_boundary = True
                    continue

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

            if progress_every > 0 and fetched >= next_progress_mark and oldest_utc is not None:
                ts_str = datetime.fromtimestamp(oldest_utc, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                print(f"    ... {fetched:,} {kind} fetched (down to {ts_str})")
                next_progress_mark = ((fetched // progress_every) + 1) * progress_every

            if hit_after_boundary:
                break
            if raw_page_oldest is None:
                break

            # Advance cursor backwards safely; avoid infinite loop on identical timestamps
            anchor = page_oldest if page_oldest is not None else raw_page_oldest
            next_before = anchor
            if cursor_before is not None and next_before >= cursor_before:
                next_before = cursor_before - 1
            if after_utc is not None and next_before < after_utc:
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
