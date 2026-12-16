"""Public (and optional credentialed) sources that can mention Claude referral links."""

from __future__ import annotations

import base64
import gzip
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping

from extract import Item, clean_text, extract_codes

USER_AGENT = "Mozilla/5.0 (compatible; ClaudePassRadar/1.0; +https://github.com/taintedsilk/claude-pass-radar)"


class SkipSource(Exception):
    """Optional source whose credentials/configuration are absent."""


# --------------------------------------------------------------------------- #
# HTTP + parsing helpers
# --------------------------------------------------------------------------- #

def http_get(
    url: str,
    *,
    timeout: float = 20,
    headers: Mapping[str, str] | None = None,
    retries: int = 1,
    method: str = "GET",
    data: bytes | None = None,
) -> bytes:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if body[:2] == b"\x1f\x8b":
                    body = gzip.decompress(body)
                return body
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - network errors vary
            last = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    assert last is not None
    raise last


def get_text(url: str, **kwargs: Any) -> str:
    return http_get(url, **kwargs).decode("utf-8", "replace")


def get_json(url: str, **kwargs: Any) -> Any:
    return json.loads(get_text(url, **kwargs))


def parse_iso(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def parse_date(value: object) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, IndexError):
        return parse_iso(s)


def parse_relative_age(text: str, now: float) -> float | None:
    t = " ".join(text.lower().split())
    m = re.search(r"(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hour|hours|d|day|days)\s+ago", t)
    if not m:
        return None
    unit = m.group(2)[0]
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return now - int(m.group(1)) * mult


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(xml_text: str, source: str) -> list[Item]:
    """Parse RSS 2.0 / Atom / RDF feeds into Items."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return []
    items: list[Item] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = ""
        link = ""
        desc_parts: list[str] = []
        date_text = ""
        author = ""
        for child in el:
            name = _local(child.tag)
            text = "".join(child.itertext())
            if name == "title":
                title = text
            elif name == "link":
                href = (child.attrib.get("href") or "").strip()
                rel = (child.attrib.get("rel") or "alternate").lower()
                if href and (rel == "alternate" or not link):
                    link = link or href
                elif not href and text.strip() and not link:
                    link = text.strip()
            elif name in ("description", "summary", "content", "encoded"):
                desc_parts.append(text)
            elif name in ("pubdate", "published", "updated", "date"):
                if not date_text:
                    date_text = text.strip()
            elif name in ("author", "creator"):
                author = text.strip()
        ts = parse_date(date_text)
        text = "\n".join(p for p in (title, link, *desc_parts) if p)
        if text.strip():
            items.append(Item(source=source, text=text, ts=ts, url=link, author=author))
    return items


# --------------------------------------------------------------------------- #
# 1. claudecoworkcourse.com guest pass directory
# --------------------------------------------------------------------------- #

DIRECTORY_URL = "https://claudecoworkcourse.com/claude-guest-passes"
_DIRECTORY_BAD_STATUS = {"archived", "retired", "expired", "dead", "claimed"}


def parse_directory_page(page: str, now: float) -> list[Item]:
    entries: list[tuple[str, float | None, str]] = []
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(1))
            props = (data.get("props") or {}).get("pageProps") or {}
            for key, default_status in (("codes", "active"), ("unverifiedCodes", "unverified")):
                for entry in props.get(key) or []:
                    if not isinstance(entry, dict):
                        continue
                    status = str(entry.get("directory_status") or default_status)
                    if status.lower() in _DIRECTORY_BAD_STATUS:
                        continue
                    url = str(entry.get("referral_url") or "")
                    if not url:
                        continue
                    entries.append((url, parse_iso(entry.get("created_at")), status))
        except (ValueError, TypeError, AttributeError):
            entries = []
    if not entries:
        # Fallback: server-rendered table (older page layout).
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.DOTALL | re.IGNORECASE):
            cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)
            if len(cells) < 4:
                continue
            status = clean_text(cells[1]).strip().lower()
            if status not in ("live", "active", "unverified"):
                continue
            ts = parse_relative_age(clean_text(cells[3]), now)
            entries.append((clean_text(cells[0]), ts, status))
    items: list[Item] = []
    for url, ts, status in entries:
        if extract_codes(url, strict=True):
            items.append(
                Item(
                    source="directory:claudecoworkcourse",
                    text=url,
                    ts=ts,
                    url=url,
                    strict=True,
                )
            )
    return items


def fetch_directory(now: float, env: Mapping[str, str]) -> list[Item]:
    page = get_text(DIRECTORY_URL, timeout=25, headers={"Accept": "text/html"})
    return parse_directory_page(page, now)


# --------------------------------------------------------------------------- #
# 2. Reddit via Arctic Shift (public mirror, no credentials)
# --------------------------------------------------------------------------- #

ARCTIC_BASE = "https://arctic-shift.photon-reddit.com/api"
DEFAULT_SUBREDDITS = [
    "ClaudeAI",
    "ClaudeCode",
    "Anthropic",
    "claude",
    "ClaudePro",
    "Claudeopus",
    "Referrallinks",
    "referralcodes",
    "Referral",
    "ReferralLinks",
    "vibecoding",
    "Freebies",
    "freemediaheckyeah",
]


def fetch_reddit_arctic(now: float, env: Mapping[str, str]) -> list[Item]:
    raw_subs = env.get("REDDIT_SUBREDDITS", "")
    subs = [s.strip().removeprefix("r/").strip("/") for s in raw_subs.split(",") if s.strip()]
    if not subs:
        subs = list(DEFAULT_SUBREDDITS)
    after = int(now) - 3600
    tasks: list[tuple[str, str, dict[str, Any]]] = []
    for sub in subs:
        tasks.append((sub, "posts", {"subreddit": sub, "limit": 25, "sort": "desc"}))
        tasks.append(
            (sub, "comments", {"subreddit": sub, "limit": 50, "sort": "desc", "after": after})
        )
    for sub in subs[:6]:
        tasks.append(
            (
                sub,
                "comments",
                {
                    "subreddit": sub,
                    "body": "claude.ai/referral",
                    "limit": 25,
                    "sort": "desc",
                    "after": after,
                },
            )
        )

    def run(task: tuple[str, str, dict[str, Any]]) -> tuple[str, str, list[dict[str, Any]] | None, str | None]:
        sub, kind, params = task
        endpoint = f"{ARCTIC_BASE}/{'posts' if kind == 'posts' else 'comments'}/search"
        url = f"{endpoint}?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=35, headers={"Accept": "application/json"}, retries=1)
            if not isinstance(data, dict) or data.get("error"):
                return sub, kind, None, str((data or {}).get("error") if isinstance(data, dict) else "bad response")
            rows = data.get("data")
            return sub, kind, rows if isinstance(rows, list) else [], None
        except Exception as exc:  # noqa: BLE001
            return sub, kind, None, str(exc)

    items: list[Item] = []
    errors: list[str] = []
    seen_keys: set[str] = set()
    with ThreadPoolExecutor(max_workers=int(env.get("ARCTIC_WORKERS", "3"))) as pool:
        futures = [pool.submit(run, task) for task in tasks]
        for fut in as_completed(futures):
            sub, kind, rows, err = fut.result()
            if err:
                errors.append(f"r/{sub}({kind}): {err}")
                continue
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                row_id = f"{kind}:{row.get('id', '')}"
                if row_id in seen_keys:
                    continue
                seen_keys.add(row_id)
                if kind == "posts":
                    if row.get("removed_by_category") or row.get("selftext") in ("[removed]", "[deleted]"):
                        continue
                    text = "\n".join(str(row.get(k) or "") for k in ("title", "selftext", "url"))
                    ts = float(row.get("created_utc") or 0) or None
                    permalink = str(row.get("permalink") or "")
                    url = f"https://www.reddit.com{permalink}" if permalink else ""
                    author = str(row.get("author") or "")
                    label = "posts"
                else:
                    body = str(row.get("body") or "")
                    if body in ("[removed]", "[deleted]") or row.get("removed_by_category"):
                        continue
                    text = body
                    ts = float(row.get("created_utc") or 0) or None
                    permalink = str(row.get("permalink") or "")
                    url = f"https://www.reddit.com{permalink}" if permalink else ""
                    author = str(row.get("author") or "")
                    label = "comments"
                items.append(
                    Item(
                        source=f"reddit_arctic:r/{sub}:{label}",
                        text=text,
                        ts=ts,
                        url=url,
                        author=author,
                    )
                )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:3]))
    return items


# --------------------------------------------------------------------------- #
# 3. Hacker News (Algolia)
# --------------------------------------------------------------------------- #

def fetch_hackernews(now: float, env: Mapping[str, str]) -> list[Item]:
    items: list[Item] = []
    errors: list[str] = []
    for query in ("claude.ai/referral", "claude.ai/invite"):
        params = {
            "query": query,
            "tags": "(story,comment)",
            "hitsPerPage": "100",
            "numericFilters": f"created_at_i>{int(now) - 7200}",
        }
        url = f"https://hn.algolia.com/api/v1/search_by_date?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            continue
        for hit in data.get("hits") or []:
            text = "\n".join(str(hit.get(k) or "") for k in ("title", "url", "story_text", "comment_text"))
            if not text.strip():
                continue
            ts_raw = hit.get("created_at_i") or parse_iso(hit.get("created_at"))
            ts = float(ts_raw) if ts_raw is not None else None
            items.append(
                Item(
                    source="hackernews",
                    text=text,
                    ts=ts,
                    url=f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                    author=str(hit.get("author") or ""),
                )
            )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 4. GitHub issues & PRs search
# --------------------------------------------------------------------------- #

def fetch_github(now: float, env: Mapping[str, str]) -> list[Item]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = env.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    items: list[Item] = []
    errors: list[str] = []
    for query in ('"claude.ai/referral"', '"claude.ai/invite"'):
        params = {"q": query, "sort": "created", "order": "desc", "per_page": "50"}
        url = f"https://api.github.com/search/issues?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, headers=headers, timeout=25)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            continue
        for issue in data.get("items") or []:
            text = "\n".join(
                str(issue.get(k) or "") for k in ("title", "body")
            )
            if not text.strip():
                continue
            items.append(
                Item(
                    source="github",
                    text=text,
                    ts=parse_iso(issue.get("created_at")),
                    url=str(issue.get("html_url") or ""),
                    author=str((issue.get("user") or {}).get("login") or ""),
                )
            )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 5. Bluesky searchPosts (public AppView or authenticated)
# --------------------------------------------------------------------------- #

def _bluesky_items(posts: list[dict[str, Any]], source: str) -> list[Item]:
    items: list[Item] = []
    for post in posts:
        rec = post.get("record") or {}
        parts = [str(rec.get("text") or "")]
        for facet in rec.get("facets") or []:
            for feat in (facet or {}).get("features") or []:
                uri = feat.get("uri") if isinstance(feat, dict) else None
                if uri:
                    parts.append(str(uri))
        embed = post.get("embed") or {}
        external = embed.get("external") if isinstance(embed, dict) else None
        if isinstance(external, dict) and external.get("uri"):
            parts.append(str(external["uri"]))
        author = str((post.get("author") or {}).get("handle") or "")
        rkey = str(post.get("uri") or "").rsplit("/", 1)[-1]
        url = f"https://bsky.app/profile/{author}/post/{rkey}" if author and rkey else ""
        ts = parse_iso(rec.get("createdAt")) or parse_iso(post.get("indexedAt"))
        items.append(Item(source=source, text="\n".join(parts), ts=ts, url=url, author=author))
    return items


def fetch_bluesky(now: float, env: Mapping[str, str]) -> list[Item]:
    handle = env.get("BLUESKY_HANDLE", "").strip()
    password = env.get("BLUESKY_APP_PASSWORD", "").strip()
    auth: str | None = None
    if handle and password:
        body = json.dumps({"identifier": handle, "password": password}).encode()
        session = json.loads(
            get_text(
                "https://bsky.social/xrpc/com.atproto.server.createSession",
                method="POST",
                data=body,
                headers={"Content-Type": "application/json"},
                timeout=20,
            )
        )
        auth = session.get("accessJwt")
    base = (
        "https://bsky.social/xrpc/app.bsky.feed.searchPosts"
        if auth
        else "https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts"
    )
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    items: list[Item] = []
    errors: list[str] = []
    for query in ("claude.ai/referral", "claude.ai/invite"):
        params = {"q": query, "sort": "latest", "limit": "100"}
        url = f"{base}?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, headers=headers, timeout=25)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            continue
        items.extend(_bluesky_items(data.get("posts") or [], "bluesky"))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 6. Mastodon / Fediverse
# --------------------------------------------------------------------------- #

MASTODON_INSTANCES = ["mastodon.social", "hachyderm.io", "fosstodon.org", "mstdn.social", "infosec.exchange", "mas.to"]
MASTODON_TAGS = ["claude", "claudeai", "claudecode"]
MASTODON_SEARCH_HOSTS = ["mastodon.social", "hachyderm.io"]


def _masto_status_item(status: dict[str, Any], source: str) -> Item:
    text = "\n".join(
        str(status.get(k) or "") for k in ("content", "url", "uri", "spoiler_text")
    )
    return Item(
        source=source,
        text=text,
        ts=parse_iso(status.get("created_at")),
        url=str(status.get("url") or status.get("uri") or ""),
        author=str((status.get("account") or {}).get("acct") or ""),
    )


def fetch_mastodon(now: float, env: Mapping[str, str]) -> list[Item]:
    tasks: list[tuple[str, str]] = []
    for host in MASTODON_INSTANCES:
        for tag in MASTODON_TAGS:
            tasks.append((host, f"https://{host}/api/v1/timelines/tag/{urllib.parse.quote(tag)}?limit=40"))
    for host in MASTODON_SEARCH_HOSTS:
        q = urllib.parse.quote("claude.ai/referral")
        tasks.append((host, f"https://{host}/api/v2/search?q={q}&type=statuses&limit=20&resolve=false"))

    def run(task: tuple[str, str]) -> tuple[str, list[dict[str, Any]] | None, str | None]:
        host, url = task
        try:
            data = get_json(url, timeout=20, headers={"Accept": "application/json"})
            if isinstance(data, list):
                return host, data, None
            if isinstance(data, dict):
                return host, data.get("statuses") or [], None
            return host, [], None
        except Exception as exc:  # noqa: BLE001
            return host, None, str(exc)

    items: list[Item] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for host, statuses, err in pool.map(run, tasks):
            if err:
                errors.append(f"{host}: {err}")
                continue
            for status in statuses or []:
                if isinstance(status, dict):
                    items.append(_masto_status_item(status, f"mastodon:{host}"))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:3]))
    return items


# --------------------------------------------------------------------------- #
# 7. Lemmy
# --------------------------------------------------------------------------- #

LEMMY_HOSTS = ["lemmy.world", "lemmy.ml", "programming.dev", "sh.itjust.works"]


def fetch_lemmy(now: float, env: Mapping[str, str]) -> list[Item]:
    hosts = [h.strip() for h in env.get("LEMMY_HOSTS", "").split(",") if h.strip()] or LEMMY_HOSTS
    items: list[Item] = []
    errors: list[str] = []
    for host in hosts:
        params = {"q": "claude.ai/referral", "type_": "All", "sort": "New", "limit": "20"}
        url = f"https://{host}/api/v3/search?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=15)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{host}: {exc}")
            continue
        if not isinstance(data, dict):
            continue
        for wrapped in data.get("posts") or []:
            post = wrapped.get("post") or {}
            text = "\n".join(str(post.get(k) or "") for k in ("name", "body", "url"))
            if not text.strip():
                continue
            items.append(
                Item(
                    source=f"lemmy:{host}",
                    text=text,
                    ts=parse_iso(post.get("published")),
                    url=str(post.get("ap_id") or f"https://{host}/post/{post.get('id')}"),
                    author=str((wrapped.get("creator") or {}).get("name") or ""),
                )
            )
        for wrapped in data.get("comments") or []:
            comment = wrapped.get("comment") or {}
            text = str(comment.get("content") or "")
            if not text.strip():
                continue
            items.append(
                Item(
                    source=f"lemmy:{host}",
                    text=text,
                    ts=parse_iso(comment.get("published")),
                    url=str(comment.get("ap_id") or f"https://{host}/comment/{comment.get('id')}"),
                    author=str((wrapped.get("creator") or {}).get("name") or ""),
                )
            )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 8. Lobsters
# --------------------------------------------------------------------------- #

def fetch_lobsters(now: float, env: Mapping[str, str]) -> list[Item]:
    data = get_json("https://lobste.rs/newest.json", timeout=20)
    items: list[Item] = []
    for story in data if isinstance(data, list) else []:
        text = "\n".join(str(story.get(k) or "") for k in ("title", "url", "description"))
        if not text.strip():
            continue
        items.append(
            Item(
                source="lobsters:stories",
                text=text,
                ts=parse_iso(story.get("created_at")),
                url=str(story.get("short_id_url") or story.get("url") or ""),
                author=str(story.get("submitter_user") or ""),
            )
        )
    try:
        feed = get_text("https://lobste.rs/comments.rss", timeout=20)
        items.extend(parse_feed(feed, "lobsters:comments"))
    except Exception:  # noqa: BLE001 - stories already succeeded
        pass
    return items


# --------------------------------------------------------------------------- #
# 9. 4chan catalog
# --------------------------------------------------------------------------- #

def fetch_fourchan(now: float, env: Mapping[str, str]) -> list[Item]:
    boards = [b.strip() for b in env.get("FOURCHAN_BOARDS", "").split(",") if b.strip()] or [
        "g",
        "biz",
        "sci",
        "a",
    ]
    items: list[Item] = []
    errors: list[str] = []
    for board in boards:
        try:
            pages = get_json(f"https://a.4cdn.org/{board}/catalog.json", timeout=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"/{board}/: {exc}")
            continue
        for page in pages if isinstance(pages, list) else []:
            for thread in (page or {}).get("threads") or []:
                com = str(thread.get("com") or "")
                sub = str(thread.get("sub") or "")
                text = f"{sub}\n{com}"
                low = text.lower()
                if "claude" not in low and "referral" not in low:
                    continue
                no = thread.get("no")
                items.append(
                    Item(
                        source=f"fourchan:{board}",
                        text=text,
                        ts=float(thread["time"]) if thread.get("time") else None,
                        url=f"https://boards.4chan.org/{board}/thread/{no}" if no else "",
                        author=str(thread.get("name") or ""),
                    )
                )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 10. Telegram public channel previews (t.me/s/<channel>)
# --------------------------------------------------------------------------- #

def parse_telegram_page(page: str, channel: str) -> list[Item]:
    items: list[Item] = []
    blocks = re.split(r'<div class="tgme_widget_message\s', page)[1:]
    for block in blocks:
        time_match = re.search(r'<time[^>]+datetime="([^"]+)"', block)
        text_match = re.search(
            r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.DOTALL
        )
        post_match = re.search(r'data-post="([^"]+)"', block)
        if not text_match and "claude.ai" not in block.lower():
            continue
        parts = [text_match.group(1) if text_match else ""]
        parts.extend(re.findall(r'href="([^"]+)"', block))
        text = "\n".join(p for p in parts if p)
        url = f"https://t.me/{post_match.group(1)}" if post_match else f"https://t.me/s/{channel}"
        items.append(
            Item(
                source=f"telegram:{channel}",
                text=text,
                ts=parse_iso(time_match.group(1)) if time_match else None,
                url=url,
            )
        )
    return items


def fetch_telegram(now: float, env: Mapping[str, str]) -> list[Item]:
    raw = env.get("TELEGRAM_CHANNELS", "").strip() or "claudereferrallinks,aiatmax"
    channels = [c.strip().strip("/") for c in raw.split(",") if c.strip()]
    items: list[Item] = []
    errors: list[str] = []
    for channel in channels:
        try:
            page = get_text(f"https://t.me/s/{urllib.parse.quote(channel)}", timeout=20, headers={"Accept": "text/html"})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{channel}: {exc}")
            continue
        items.extend(parse_telegram_page(page, channel))
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# 11. RSS / Atom feeds (NodeLoc, Linux.do, V2EX, extras, news search)
# --------------------------------------------------------------------------- #

DEFAULT_RSS_FEEDS = [
    "https://www.nodeloc.com/latest.rss",
    "https://linux.do/latest.rss",
    "https://www.v2ex.com/index.xml",
]
NEWS_RSS_FEEDS = [
    "https://news.google.com/rss/search?q=%22claude.ai%2Freferral%22&hl=en-US&gl=US&ceid=US:en",
    "https://www.bing.com/news/search?q=%22claude.ai%2Freferral%22&format=rss",
]


def _fetch_feeds(feeds: list[str], prefix: str, env: Mapping[str, str]) -> list[Item]:
    items: list[Item] = []
    errors: list[str] = []
    if not feeds:
        return items

    def one(feed: str) -> tuple[str, list[Item] | None, str | None]:
        try:
            text = get_text(feed, timeout=20, headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"})
            host = urllib.parse.urlparse(feed).netloc or "feed"
            return feed, parse_feed(text, f"{prefix}:{host}"), None
        except Exception as exc:  # noqa: BLE001
            return feed, None, str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for feed, parsed, err in pool.map(one, feeds):
            if err:
                errors.append(f"{feed}: {err}")
                continue
            items.extend(parsed or [])
    if not items and errors and len(errors) == len(feeds):
        raise RuntimeError("; ".join(errors[:2]))
    return items


def fetch_rss(now: float, env: Mapping[str, str]) -> list[Item]:
    feeds = list(DEFAULT_RSS_FEEDS)
    feeds.extend(u.strip() for u in env.get("EXTRA_RSS_FEEDS", "").split(",") if u.strip())
    return _fetch_feeds(feeds, "rss", env)


def fetch_news_rss(now: float, env: Mapping[str, str]) -> list[Item]:
    feeds = list(NEWS_RSS_FEEDS)
    feeds.extend(u.strip() for u in env.get("EXTRA_NEWS_FEEDS", "").split(",") if u.strip())
    return _fetch_feeds(feeds, "news_rss", env)


# --------------------------------------------------------------------------- #
# 12. X / Reddit keyword search via Weir (optional, throttled by caller)
# --------------------------------------------------------------------------- #

def fetch_weir(now: float, env: Mapping[str, str]) -> list[Item]:
    key = env.get("WEIR_API_KEY", "").strip()
    if not key:
        raise SkipSource("WEIR_API_KEY not set")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    items: list[Item] = []
    since = datetime.fromtimestamp(now - 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    until = datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    x_body = {
        "query": "url:claude.ai/referral -filter:nativeretweets",
        "since": since,
        "until": until,
        "sort": "latest",
        "limit": 20,
    }
    x_data = get_json(
        "https://api.weirapp.io/v1/x/search",
        method="POST",
        data=json.dumps(x_body).encode(),
        headers=headers,
        timeout=30,
    )
    for post in (x_data or {}).get("data") or []:
        parts = [str(post.get("text") or "")]
        entities = post.get("entities") or {}
        for url_obj in entities.get("urls") or []:
            if isinstance(url_obj, dict):
                parts.append(str(url_obj.get("expandedUrl") or url_obj.get("expanded_url") or url_obj.get("url") or ""))
            elif isinstance(url_obj, str):
                parts.append(url_obj)
        items.append(
            Item(
                source="weir:x",
                text="\n".join(parts),
                ts=parse_iso(post.get("createdAt")),
                url=str(post.get("url") or ""),
                author=str(post.get("authorHandle") or post.get("handle") or ""),
            )
        )
    try:
        r_body = {
            "query": 'url:claude.ai/referral OR "claude.ai/referral/"',
            "sort": "new",
            "time": "hour",
            "limit": 20,
        }
        r_data = get_json(
            "https://api.weirapp.io/v1/reddit/search",
            method="POST",
            data=json.dumps(r_body).encode(),
            headers=headers,
            timeout=30,
        )
        for post in (r_data or {}).get("data") or []:
            parts = [
                str(post.get(k) or "")
                for k in ("title", "selftext", "urlOverriddenByDest", "url")
            ]
            permalink = str(post.get("permalink") or "")
            items.append(
                Item(
                    source="weir:reddit",
                    text="\n".join(parts),
                    ts=parse_iso(post.get("createdAt")),
                    url=f"https://www.reddit.com{permalink}" if permalink else str(post.get("url") or ""),
                )
            )
    except Exception:  # noqa: BLE001 - keep X results if Reddit search fails
        pass
    return items


# --------------------------------------------------------------------------- #
# 13. Reddit OAuth API (optional)
# --------------------------------------------------------------------------- #

def fetch_reddit_oauth(now: float, env: Mapping[str, str]) -> list[Item]:
    client_id = env.get("REDDIT_CLIENT_ID", "").strip()
    client_secret = env.get("REDDIT_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        raise SkipSource("REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET not set")
    ua = env.get("REDDIT_USER_AGENT", "").strip() or USER_AGENT
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    token_body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
    token_data = get_json(
        "https://www.reddit.com/api/v1/access_token",
        method="POST",
        data=token_body,
        headers={
            "Authorization": f"Basic {basic}",
            "User-Agent": ua,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        timeout=20,
    )
    access = (token_data or {}).get("access_token")
    if not access:
        raise RuntimeError(f"reddit token error: {str(token_data)[:120]}")
    headers = {"Authorization": f"Bearer {access}", "User-Agent": ua, "Accept": "application/json"}
    items: list[Item] = []
    for query in ('"claude.ai/referral"', '"claude.ai/invite"'):
        params = {"q": query, "sort": "new", "limit": "100", "t": "hour"}
        data = get_json(
            f"https://oauth.reddit.com/search?{urllib.parse.urlencode(params)}",
            headers=headers,
            timeout=25,
        )
        children = ((data or {}).get("data") or {}).get("children") or []
        for child in children:
            row = child.get("data") or {}
            text = "\n".join(str(row.get(k) or "") for k in ("title", "selftext", "url", "body"))
            if not text.strip():
                continue
            permalink = str(row.get("permalink") or "")
            items.append(
                Item(
                    source="reddit_oauth",
                    text=text,
                    ts=float(row.get("created_utc") or 0) or None,
                    url=f"https://www.reddit.com{permalink}" if permalink else "",
                    author=str(row.get("author") or ""),
                )
            )
    return items


# --------------------------------------------------------------------------- #
# 14. SearXNG instances (optional; configured via SEARX_INSTANCES)
# --------------------------------------------------------------------------- #

def fetch_searx(now: float, env: Mapping[str, str]) -> list[Item]:
    raw = env.get("SEARX_INSTANCES", "").strip()
    if not raw:
        raise SkipSource("SEARX_INSTANCES not set")
    items: list[Item] = []
    errors: list[str] = []
    for base in [x.strip() for x in raw.split(",") if x.strip()]:
        params = {"q": '"claude.ai/referral"', "format": "json", "time_range": "day"}
        url = f"{base.rstrip('/')}/search?{urllib.parse.urlencode(params)}"
        try:
            data = get_json(url, timeout=20)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{base}: {exc}")
            continue
        host = urllib.parse.urlparse(base).netloc or base
        for result in (data or {}).get("results") or []:
            text = "\n".join(str(result.get(k) or "") for k in ("title", "url", "content"))
            if not text.strip():
                continue
            items.append(
                Item(
                    source=f"searx:{host}",
                    text=text,
                    ts=now,
                    url=str(result.get("url") or ""),
                )
            )
    if not items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return items


# --------------------------------------------------------------------------- #
# Registry: (name, fetcher, max_age_minutes override or None)
# --------------------------------------------------------------------------- #

SourceFn = Callable[[float, Mapping[str, str]], list[Item]]

SOURCES: list[tuple[str, SourceFn, float | None]] = [
    ("directory", fetch_directory, None),
    ("reddit_arctic", fetch_reddit_arctic, None),
    ("hackernews", fetch_hackernews, None),
    ("github", fetch_github, None),
    ("bluesky", fetch_bluesky, None),
    ("mastodon", fetch_mastodon, None),
    ("lemmy", fetch_lemmy, None),
    ("lobsters", fetch_lobsters, None),
    ("fourchan", fetch_fourchan, None),
    ("telegram", fetch_telegram, None),
    ("rss", fetch_rss, None),
    ("news_rss", fetch_news_rss, None),
    ("weir", fetch_weir, None),
    ("reddit_oauth", fetch_reddit_oauth, None),
    ("searx", fetch_searx, None),
]
