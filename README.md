# Claude Pass Radar

Scrapes public sources for fresh Claude Pro / Claude Code 7-day guest-pass referral links (`https://claude.ai/referral/<code>`), deduplicates them, optionally verifies them, and alerts you. Runs for free on GitHub Actions every 5 minutes.

## Sources

| Source | What it scans | Credentials |
|---|---|---|
| `directory` | claudecoworkcourse.com live guest-pass directory (active + unverified) | none |
| `reddit_arctic` | 13 subreddits via public Arctic Shift API: new posts, new comments, and keyword comment search | none |
| `hackernews` | Algolia HN search (stories + comments) | none |
| `github` | GitHub issues / PRs search | `GITHUB_TOKEN` (automatic in Actions) |
| `bluesky` | Bluesky `searchPosts` (public AppView) | none, or optional handle + app password |
| `mastodon` | Tag timelines + search on 6 Fediverse instances | none |
| `lemmy` | Search on 4 Lemmy instances | none |
| `lobsters` | Newest stories + comments RSS | none |
| `fourchan` | Catalog of boards `g`, `biz`, `sci`, `a` | none |
| `telegram` | Public channel previews (`t.me/s/...`, default `claudereferrallinks`, `aiatmax`) | none |
| `rss` | NodeLoc, Linux.do, V2EX + `EXTRA_RSS_FEEDS` | none |
| `news_rss` | Google News + Bing News RSS search | none |
| `weir` | X/Twitter + Reddit keyword search via Weir free API (throttled) | `WEIR_API_KEY` (optional) |
| `reddit_oauth` | Reddit OAuth search | `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` (optional) |
| `searx` | SearXNG JSON search | `SEARX_INSTANCES` (optional) |

Every source is independent: a dead or rate-limited source logs an error and the rest keep working.

## How it works

1. All sources are fetched in parallel (Python stdlib only, no dependencies).
2. Links are extracted from plain text / HTML, strikethrough / edge-case offers removed, placeholder codes rejected, and items filtered by freshness (`MAX_AGE_MINUTES`, default 30).
3. Candidates are deduplicated by referral code across sources; the earliest timestamp and best permalink are kept. State (`state/seen.json`) persists across Actions runs via `actions/cache`.
4. Optional best-effort verification via `https://claude.ai/api/referral/code/<code>` labels each candidate `valid`, `invalid`, or `unverified`. Invalid links are still reported; valid ones are listed first.
5. Notifications:
   - **Discord webhook** if `DISCORD_WEBHOOK_URL` secret is set (embed per pass, up to 10 per message).
   - **Telegram** if `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID(S)` secrets are set (batches of 5).
   - Fallback: **a GitHub issue** per run with findings (uses `GITHUB_TOKEN`, no setup).
   - Always written to the Actions job summary and uploaded as `out/findings.json` artifact.

## Setup

1. Create a **public** GitHub repo (public repos get free unlimited standard Actions minutes) and push this folder. Or fork/copy this repo.
2. Add notification secrets (any combination):
   - `DISCORD_WEBHOOK_URL` — Discord channel webhook URL (Channel Settings → Integrations → Webhooks).
   - `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` — create a bot with [@BotFather](https://t.me/BotFather), then get your chat id from `https://api.telegram.org/bot<TOKEN>/getUpdates`.
3. Make sure **Settings → Actions → General → Workflow permissions** allows read/write if you rely on the issue fallback (the workflow requests `issues: write`).
4. Go to **Actions → Claude Pass Radar → Run workflow** to test immediately (`dry_run` optional).
5. Optional secrets: `WEIR_API_KEY`, `REDDIT_CLIENT_ID` + `REDDIT_CLIENT_SECRET`, `BLUESKY_HANDLE` + `BLUESKY_APP_PASSWORD`.
6. Optional repo variables: `MAX_AGE_MINUTES`, `DIRECTORY_MAX_AGE_MINUTES`, `TELEGRAM_CHANNELS`, `EXTRA_RSS_FEEDS`.

The workflow runs on `*/5 * * * *` (GitHub may delay scheduled runs under load). Disable it from the Actions menu to stop monitoring.

## Local usage

```bash
python radar.py sources            # list source names
python radar.py scan --dry-run     # scan and print findings, no notify/state writes
python radar.py scan --only hackernews,directory
python radar.py test-notify        # send a test message to configured notifier(s)
python -m unittest -q              # offline unit tests
```

## Notes / limits

- Guest passes are single-use and claimed within seconds sometimes; this tool only surfaces public links as fast as its polling cadence allows. Redemption is first-come-first-served and not guaranteed.
- Links are canonicalized to `https://claude.ai/referral/<code>` (tracking query strings dropped).
- Reddit's own `.json`/RSS endpoints block cloud IPs; Arctic Shift is used instead and can be slow or briefly rate-limited.
- Reusing other projects' ideas: this aggregator was inspired by `Dexteristickx/claude-referral-monitor`, `mosesfawole/claude-referral-monitor`, `icksannugrahaa/claude-referral-hunter`, and `rullxd/claude-pass-hunter`.
