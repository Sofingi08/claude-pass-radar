"""Claude Pass Radar: scrape public sources for fresh Claude guest-pass links."""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Mapping

import sources
from extract import Item, clean_text, code_snippet, extract_codes

DEFAULT_MAX_AGE_MINUTES = 30.0
DEFAULT_TELEGRAM_MAX_LENGTH = 4096
DEFAULT_OVERRIDES = {"directory": 24 * 60.0, "rss": 90.0, "news_rss": 180.0}
STATE_PATH = os.environ.get("STATE_PATH", "state/seen.json")
OUT_PATH = os.environ.get("OUT_PATH", "out/findings.json")


# --------------------------------------------------------------------------- #
# State + aggregation
# --------------------------------------------------------------------------- #

def load_state(path: str = STATE_PATH) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("seen", {})
            data.setdefault("weir_last_run", 0)
            return data
    except (FileNotFoundError, ValueError, OSError):
        pass
    return {"seen": {}, "weir_last_run": 0, "last_run": None}


def save_state(state: dict[str, Any], path: str = STATE_PATH, now: float | None = None) -> None:
    now = now if now is not None else time.time()
    retention = float(os.environ.get("SEEN_RETENTION_DAYS", "14")) * 86400
    cutoff = now - retention
    seen = state.get("seen") or {}
    state["seen"] = {
        code: meta
        for code, meta in seen.items()
        if float((meta or {}).get("detected_at_ts") or (meta or {}).get("first_seen_ts") or 0) >= cutoff
    }
    state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def base_source(source: str) -> str:
    return source.split(":", 1)[0]


def aggregate_items(
    items: list[Item],
    now: float,
    max_age_minutes: float = DEFAULT_MAX_AGE_MINUTES,
    overrides: Mapping[str, float] | None = None,
    allow_undated: bool = False,
) -> dict[str, dict[str, Any]]:
    """Turn raw items into fresh, plausible candidates keyed by referral code."""
    limits = dict(DEFAULT_OVERRIDES)
    if overrides:
        limits.update(overrides)
    candidates: dict[str, dict[str, Any]] = {}
    for item in items:
        limit_minutes = limits.get(base_source(item.source), max_age_minutes)
        ts = item.ts
        if ts is None:
            if not allow_undated:
                continue
            ts = now
        age = now - ts
        if age > limit_minutes * 60:
            continue
        codes = extract_codes(item.text, strict=item.strict)
        if not codes:
            continue
        for code in codes:
            rec = candidates.get(code)
            if rec is None:
                candidates[code] = {
                    "code": code,
                    "ts": ts,
                    "url": item.url,
                    "sources": [item.source],
                    "author": item.author,
                    "snippet": code_snippet(item.text, code),
                }
            else:
                if ts < rec["ts"]:
                    rec["ts"] = ts
                    if item.url:
                        rec["url"] = item.url
                    rec["snippet"] = code_snippet(item.text, code)
                if item.source not in rec["sources"] and len(rec["sources"]) < 6:
                    rec["sources"].append(item.source)
    for rec in candidates.values():
        rec["ts"] = float(rec["ts"])
    return candidates


# --------------------------------------------------------------------------- #
# Optional link verification
# --------------------------------------------------------------------------- #

def verify_code(code: str, timeout: float = 8.0) -> str:
    """Best-effort check via Anthropic's public referral status endpoint."""
    url = f"https://claude.ai/api/referral/code/{urllib.parse.quote(code)}"
    try:
        body = sources.http_get(
            url,
            timeout=timeout,
            headers={
                "Accept": "application/json",
                "Referer": "https://claude.ai/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            },
        )
        data = json.loads(body.decode("utf-8", "replace"))
        if isinstance(data, dict):
            valid = data.get("is_valid")
            if valid is True:
                return "valid"
            if valid is False:
                return "invalid"
    except Exception:  # noqa: BLE001 - Cloudflare/404/etc. => unverified
        return "unverified"
    return "unverified"


# --------------------------------------------------------------------------- #
# Notifiers
# --------------------------------------------------------------------------- #

def _telegram_chats(env: Mapping[str, str]) -> list[str]:
    raw = env.get("TELEGRAM_CHAT_IDS") or env.get("TELEGRAM_CHAT_ID") or ""
    return [c.strip() for c in raw.replace(" ", ",").split(",") if c.strip()]


def _status_label(status: str) -> str:
    return {
        "valid": "✅ valid (checked)",
        "invalid": "⚠️ expired / already claimed",
        "unverified": "❔ unverified (could not check)",
    }.get(status, "❔ unverified")


def _findings_markdown(findings: list[dict[str, Any]], now: float) -> str:
    lines: list[str] = []
    for f in findings:
        age_min = max(0, int((now - f["ts"]) // 60))
        lines.append(
            f"- [{f['code']}](https://claude.ai/referral/{f['code']}) — "
            f"{_status_label(f.get('status', 'unverified'))} — "
            f"source: {', '.join(f['sources'])} — {age_min}m ago"
        )
    return "\n".join(lines)


def _telegram_message(batch: list[dict[str, Any]], now: float) -> str:
    blocks: list[str] = []
    for f in batch:
        link = f"https://claude.ai/referral/{f['code']}"
        age_min = max(0, int((now - f["ts"]) // 60))
        src = ", ".join(f["sources"][:3])
        snippet = clean_text(f.get("snippet") or "")[:200]
        lines = [
            "🎁 <b>Claude guest pass found</b>",
            f'<a href="{html.escape(link, quote=True)}">{html.escape(link)}</a>',
            f"Status: {html.escape(_status_label(f.get('status', 'unverified')))}",
            f"Source: {html.escape(src)}",
            f"First seen: {age_min}m ago",
        ]
        if snippet:
            lines.append(f"<i>{html.escape(snippet)}</i>")
        blocks.append("\n".join(lines))
    return "🎁 <b>Claude guest passes found ({})</b>\n\n{}".format(len(batch), "\n\n➖➖➖➖➖\n\n".join(blocks))


def _telegram_messages(findings: list[dict[str, Any]], now: float, max_length: int = DEFAULT_TELEGRAM_MAX_LENGTH) -> list[str]:
    """Group all findings into the fewest messages fitting Telegram's limit."""
    if max_length < 1:
        raise ValueError("max_length must be positive")
    messages: list[str] = []
    batch: list[dict[str, Any]] = []
    for finding in findings:
        candidate = batch + [finding]
        if batch and len(_telegram_message(candidate, now)) > max_length:
            messages.append(_telegram_message(batch, now))
            batch = [finding]
        else:
            batch = candidate
    if batch:
        messages.append(_telegram_message(batch, now))
    return messages


def send_telegram(token: str, chat_id: str, text: str, timeout: float = 20.0) -> None:
    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
    ).encode()
    body = sources.http_get(
        f"https://api.telegram.org/bot{token}/sendMessage",
        method="POST",
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
        retries=1,
    )
    data = json.loads(body.decode("utf-8", "replace"))
    if not data.get("ok"):
        raise RuntimeError(f"telegram error: {str(data)[:200]}")


def _discord_embeds(batch: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    embeds: list[dict[str, Any]] = []
    for f in batch:
        link = f"https://claude.ai/referral/{f['code']}"
        age_min = max(0, int((now - f["ts"]) // 60))
        status = f.get("status", "unverified")
        snippet = clean_text(f.get("snippet") or "")[:300]
        color = 0x2ECC71 if status == "valid" else (0xE74C3C if status == "invalid" else 0xF39C12)
        embeds.append(
            {
                "title": f"Claude guest pass — {_status_label(status)}",
                "url": link,
                "description": snippet or link,
                "color": color,
                "fields": [
                    {"name": "Link", "value": f"[{f['code']}]({link})", "inline": False},
                    {"name": "Source", "value": ", ".join(f["sources"][:4]) or "unknown", "inline": True},
                    {"name": "First seen", "value": f"{age_min}m ago", "inline": True},
                ],
            }
        )
    return embeds


def send_discord(webhook_url: str, batch: list[dict[str, Any]], now: float, timeout: float = 20.0) -> None:
    payload = {
        "username": "Claude Pass Radar",
        "allowed_mentions": {"parse": []},
        "embeds": _discord_embeds(batch, now),
    }
    sources.http_get(
        webhook_url,
        method="POST",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        timeout=timeout,
        retries=1,
    )


def create_github_issue(repo: str, token: str, findings: list[dict[str, Any]], now: float) -> str:
    title = f"Claude guest pass links found ({len(findings)})"
    body = "New fresh Claude guest-pass referral links were found:\n\n" + _findings_markdown(findings, now)
    body += "\n\n_Redemption is first-come-first-served; check links quickly._"
    payload = json.dumps({"title": title, "body": body}).encode()
    resp = sources.http_get(
        f"https://api.github.com/repos/{repo}/issues",
        method="POST",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        timeout=20,
    )
    data = json.loads(resp.decode("utf-8", "replace"))
    return str(data.get("html_url") or "")


def write_step_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(markdown + "\n")
        except OSError:
            pass


def write_output(payload: dict[str, Any], path: str = OUT_PATH) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Scan command
# --------------------------------------------------------------------------- #

def run_scan(args: argparse.Namespace) -> int:
    env = os.environ
    now = time.time()
    state = load_state()
    max_age = float(args.max_age or env.get("MAX_AGE_MINUTES") or DEFAULT_MAX_AGE_MINUTES)
    overrides = {
        "directory": float(env.get("DIRECTORY_MAX_AGE_MINUTES") or DEFAULT_OVERRIDES["directory"]),
        "rss": float(env.get("RSS_MAX_AGE_MINUTES") or DEFAULT_OVERRIDES["rss"]),
        "news_rss": float(env.get("NEWS_MAX_AGE_MINUTES") or DEFAULT_OVERRIDES["news_rss"]),
    }
    allow_undated = env.get("ALLOW_UNDATED", "0") == "1"

    only_raw = args.only or env.get("SOURCES", "")
    only = {s.strip() for s in only_raw.split(",") if s.strip()}

    weir_key = env.get("WEIR_API_KEY", "").strip()
    weir_interval = float(env.get("WEIR_MIN_INTERVAL_SECONDS") or 1800)
    weir_due = bool(weir_key) and (now - float(state.get("weir_last_run") or 0) >= weir_interval)

    selected: list[tuple[str, sources.SourceFn]] = []
    for name, fn, _override in sources.SOURCES:
        if only and name not in only:
            continue
        if name == "weir" and not weir_due:
            selected.append((name, fn))  # will be skipped via marker
            continue
        selected.append((name, fn))

    health: dict[str, dict[str, Any]] = {}
    all_items: list[Item] = []

    def call(name: str, fn: sources.SourceFn) -> tuple[str, list[Item] | None, str | None, bool]:
        if name == "weir" and weir_key and not weir_due:
            return name, None, "throttled (WEIR_MIN_INTERVAL_SECONDS)", True
        try:
            return name, fn(now, env), None, False
        except sources.SkipSource as exc:
            return name, None, f"skipped: {exc}", True
        except Exception as exc:  # noqa: BLE001
            return name, None, f"{type(exc).__name__}: {str(exc)[:180]}", False

    workers = int(env.get("SOURCE_WORKERS") or 8)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(call, name, fn) for name, fn in selected]
        for fut in as_completed(futures):
            name, items, err, skipped = fut.result()
            if err:
                health[name] = {"skipped": err} if skipped else {"error": err}
                if not skipped:
                    print(f"[source] {name}: ERROR {err}")
                continue
            all_items.extend(items or [])
            health[name] = {"items": len(items or [])}
            print(f"[source] {name}: {len(items or [])} items")

    failed = [n for n, h in health.items() if "error" in h]
    succeeded = [n for n, h in health.items() if "items" in h]
    if selected and not succeeded and failed:
        message = f"All sources failed: {', '.join(failed)}"
        print(message, file=sys.stderr)
        write_step_summary(f"## Claude Pass Radar\n\n❌ {message}")
        return 1

    candidates = aggregate_items(all_items, now, max_age, overrides, allow_undated)
    seen = state.get("seen") or {}
    fresh = [c for c in candidates.values() if c["code"] not in seen]
    fresh.sort(key=lambda c: c["ts"], reverse=True)

    if env.get("VERIFY_LINKS", "1") != "0" and fresh:
        with ThreadPoolExecutor(max_workers=int(env.get("VERIFY_WORKERS") or 4)) as pool:
            statuses = list(pool.map(verify_code, [c["code"] for c in fresh]))
        for cand, status in zip(fresh, statuses):
            cand["status"] = status
    else:
        for cand in fresh:
            cand.setdefault("status", "unverified")

    # Valid links first, then newest first.
    fresh.sort(key=lambda c: (0 if c.get("status") == "valid" else 1, -c["ts"]))

    payload_findings = [
        {
            "code": c["code"],
            "url": f"https://claude.ai/referral/{c['code']}",
            "status": c.get("status", "unverified"),
            "sources": c["sources"],
            "first_seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(c["ts"])),
            "age_minutes": round(max(0.0, (now - c["ts"]) / 60), 1),
            "permalink": c.get("url") or "",
            "snippet": clean_text(c.get("snippet") or ""),
        }
        for c in fresh
    ]

    print(f"[radar] items={len(all_items)} candidates={len(candidates)} fresh={len(fresh)}")
    for f in payload_findings:
        print(f"  {f['url']} [{f['status']}] {', '.join(f['sources'])}")

    summary_lines = [
        "## Claude Pass Radar",
        "",
        f"- Sources succeeded: {len(succeeded)}; failed: {len(failed)}",
        f"- Fresh candidates: {len(fresh)}",
    ]
    if failed:
        summary_lines.append(f"- Failed sources: {', '.join(failed)}")
    if payload_findings:
        summary_lines += ["", "### New findings", _findings_markdown(fresh, now)]
    summary = "\n".join(summary_lines)
    write_step_summary(summary)

    payload = {
        "scanned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "sources": health,
        "findings": payload_findings,
    }
    write_output(payload)

    if args.dry_run:
        print("[radar] dry run: no notifications, no state changes")
        return 0

    delivered = True
    if payload_findings:
        token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        chats = _telegram_chats(env)
        discord_url = env.get("DISCORD_WEBHOOK_URL", "").strip()
        repo = env.get("GITHUB_REPOSITORY", "").strip()
        gh_token = env.get("GITHUB_TOKEN", "").strip()
        notified = False
        try:
            if token and chats:
                telegram_messages = _telegram_messages(fresh, now, int(env.get("TELEGRAM_MAX_MESSAGE_LENGTH") or DEFAULT_TELEGRAM_MAX_LENGTH))
                for chat in chats:
                    for text in telegram_messages:
                        send_telegram(token, chat, text)
                print(f"[radar] sent {len(fresh)} findings in {len(telegram_messages)} Telegram message(s) to {len(chats)} chat(s)")
                notified = True
            if discord_url:
                for offset in range(0, len(fresh), 10):
                    send_discord(discord_url, fresh[offset : offset + 10], now)
                print(f"[radar] sent {len(fresh)} findings to Discord webhook")
                notified = True
            if not notified:
                if gh_token and repo and env.get("ISSUE_FALLBACK", "1") != "0":
                    issue_url = create_github_issue(repo, gh_token, fresh, now)
                    print(f"[radar] created GitHub issue: {issue_url}")
                else:
                    print("[radar] no notifier configured; findings printed to stdout/summary only")
        except Exception as exc:  # noqa: BLE001
            print(f"[radar] delivery failed: {exc}", file=sys.stderr)
            delivered = False

    if delivered:
        seen_map = state.setdefault("seen", {})
        for c in fresh:
            seen_map[c["code"]] = {
                "first_seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(c["ts"])),
                "first_seen_ts": c["ts"],
                "detected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "detected_at_ts": now,
                "source": c["sources"][0] if c["sources"] else "",
                "url": c.get("url") or "",
            }
        if weir_key and health.get("weir", {}).get("items") is not None:
            state["weir_last_run"] = now
        save_state(state, now=now)
    return 0 if delivered else 1


def run_test_notify() -> int:
    env = os.environ
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chats = _telegram_chats(env)
    discord_url = env.get("DISCORD_WEBHOOK_URL", "").strip()
    if not ((token and chats) or discord_url):
        print("No notifier configured (set DISCORD_WEBHOOK_URL or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID).")
        return 1
    now = time.time()
    sample = [
        {
            "code": "TESTONLYNOTREAL",
            "ts": now,
            "sources": ["test"],
            "status": "unverified",
            "snippet": "Claude Pass Radar test notification.",
        }
    ]
    if token and chats:
        for chat in chats:
            send_telegram(token, chat, _telegram_message(sample, now))
        print(f"Test message sent to {len(chats)} Telegram chat(s).")
    if discord_url:
        send_discord(discord_url, sample, now)
        print("Test message sent to Discord webhook.")
    return 0


def list_sources() -> int:
    for name, fn, override in sources.SOURCES:
        extra = f" (max_age override: {override}m)" if override else ""
        print(f"{name:14s} {fn.__name__}{extra}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape public sources for Claude guest-pass referral links.")
    sub = parser.add_subparsers(dest="cmd")
    scan = sub.add_parser("scan", help="run one scan")
    scan.add_argument("--dry-run", action="store_true", help="print findings without notifying or saving state")
    scan.add_argument("--max-age", type=float, help="freshness window in minutes")
    scan.add_argument("--only", help="comma-separated source names")
    sub.add_parser("test-notify", help="send a Telegram test message")
    sub.add_parser("sources", help="list source names")
    args = parser.parse_args(argv)
    if args.cmd == "sources":
        return list_sources()
    if args.cmd == "test-notify":
        return run_test_notify()
    if args.cmd is None:
        args = argparse.Namespace(cmd="scan", dry_run=False, max_age=None, only=None)
    return run_scan(args)


if __name__ == "__main__":
    raise SystemExit(main())
