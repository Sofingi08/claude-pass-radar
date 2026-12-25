"""Offline unit tests for Claude Pass Radar (no network)."""

from __future__ import annotations

import json
import time
import unittest

import extract
import radar
import sources
from extract import Item


class ExtractTests(unittest.TestCase):
    def test_plain_and_query_links(self):
        text = "Try https://claude.ai/referral/AbCdEf1234?s=duet and https://claude.ai/invite/XyZ_987654."
        self.assertEqual(extract.extract_codes(text), ["AbCdEf1234", "XyZ_987654"])

    def test_html_unescape_and_repeated_code(self):
        text = "<p>pass: https://claude.ai/referral/E8rPB6nmxA?a=1&amp;b=2</p>"
        self.assertEqual(extract.extract_codes(text), ["E8rPB6nmxA"])
        self.assertEqual(extract.extract_codes("claude.ai/referral/E8rPB6nmxA and E8rPB6nmxA"), ["E8rPB6nmxA"])

    def test_struck_out_links_ignored(self):
        text = "~~https://claude.ai/referral/AbCdEf1234~~ <s><a>https://claude.ai/referral/QwErTy9876</a></s>"
        self.assertEqual(extract.extract_codes(text), [])

    def test_percent_encoded_link(self):
        text = "https%3A%2F%2Fclaude.ai%2Freferral%2FAbCdEf1234"
        self.assertEqual(extract.extract_codes(text), ["AbCdEf1234"])

    def test_placeholders_rejected(self):
        for bad in ("zzzztestnotreal", "example", "xxxxxx", "12345678", "YourCode", "placeholder"):
            url = f"https://claude.ai/referral/{bad}"
            self.assertEqual(extract.extract_codes(url), [], bad)

    def test_strict_rejects_wordy_all_lower_codes(self):
        self.assertTrue(extract.is_plausible_code("qoE8m0YjfQ", strict=True))
        self.assertTrue(extract.is_plausible_code("2930ok", strict=True))
        self.assertFalse(extract.is_plausible_code("jennyjenkins", strict=True))

    def test_clean_text_strips_scripts(self):
        self.assertNotIn("evil", extract.clean_text("<script>evil()</script><p>hi</p>"))


class DirectoryTests(unittest.TestCase):
    def test_next_data_parsing(self):
        now = time.time()
        payload = {
            "props": {
                "pageProps": {
                    "codes": [
                        {
                            "referral_url": "https://claude.ai/referral/qoE8m0YjfQ?s=ios",
                            "directory_status": "active",
                            "created_at": "2026-12-16T10:00:00+00:00",
                        },
                        {
                            "referral_url": "https://claude.ai/referral/AbCdEf1234",
                            "directory_status": "archived",
                            "created_at": "2026-12-16T10:00:00+00:00",
                        },
                        {
                            "referral_url": "https://claude.ai/referral/jennyjenkins",
                            "directory_status": "active",
                            "created_at": "2026-12-16T10:00:00+00:00",
                        },
                    ],
                    "unverifiedCodes": [
                        {
                            "referral_url": "https://claude.ai/referral/AbCdEf1234",
                            "directory_status": "unverified",
                            "created_at": "2026-12-16T10:00:00+00:00",
                        }
                    ],
                }
            }
        }
        page = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'
        items = sources.parse_directory_page(page, now)
        codes = sorted(extract.extract_codes(i.text, strict=i.strict)[0] for i in items)
        self.assertEqual(codes, ["AbCdEf1234", "qoE8m0YjfQ"])

    def test_table_fallback_relative_age(self):
        now = 1_800_000_000.0
        page = (
            "<table>"
            "<tr><td>https://claude.ai/referral/AbCdEf1234</td><td>Live</td><td>3</td><td>5m ago</td></tr>"
            "<tr><td>https://claude.ai/referral/QwErTy9876</td><td>Retired</td><td>9</td><td>1h ago</td></tr>"
            "</table>"
        )
        items = sources.parse_directory_page(page, now)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].ts, now - 300)


class FeedTests(unittest.TestCase):
    RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
    <item><title>Free pass</title><link>https://example.com/post/1</link>
    <description>&lt;p&gt;Grab https://claude.ai/referral/AbCdEf1234 now&lt;/p&gt;</description>
    <pubDate>Wed, 16 Dec 2026 10:00:00 +0000</pubDate></item></channel></rss>"""

    ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
    <entry><title>hi</title><link rel="alternate" href="https://example.com/2"/>
    <content type="html">https://claude.ai/referral/QwErTy9876</content>
    <updated>2026-12-16T10:00:00Z</updated></entry></feed>"""

    def test_rss(self):
        items = sources.parse_feed(self.RSS, "rss:test")
        self.assertEqual(len(items), 1)
        self.assertIsNotNone(items[0].ts)
        self.assertEqual(extract.extract_codes(items[0].text), ["AbCdEf1234"])

    def test_atom(self):
        items = sources.parse_feed(self.ATOM, "rss:test")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://example.com/2")
        self.assertEqual(extract.extract_codes(items[0].text), ["QwErTy9876"])


class TelegramTests(unittest.TestCase):
    PAGE = """
    <div class="tgme_widget_message " data-post="chan/1">
      <div class="tgme_widget_message_text js-message_text">free pass <a href="https://claude.ai/referral/AbCdEf1234">link</a></div>
      <time datetime="2026-12-16T10:00:00+00:00"></time>
    </div>
    <div class="tgme_widget_message " data-post="chan/2">
      <div class="tgme_widget_message_text">no links here</div>
      <time datetime="2026-12-16T09:00:00+00:00"></time>
    </div>
    """

    def test_parse(self):
        items = sources.parse_telegram_page(self.PAGE, "chan")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].source, "telegram:chan")
        self.assertEqual(items[0].ts, sources.parse_iso("2026-12-16T10:00:00+00:00"))
        self.assertEqual(extract.extract_codes(items[0].text), ["AbCdEf1234"])

    def test_findings_are_grouped(self):
        now = 1_800_000_000.0
        findings = [{"code": "AbCdEf1234", "ts": now, "sources": ["reddit"], "snippet": "one"}, {"code": "QwErTy9876", "ts": now, "sources": ["rss"], "snippet": "two"}]
        messages = radar._telegram_messages(findings, now)
        self.assertEqual(len(messages), 1)
        self.assertIn("Claude guest passes found (2)", messages[0])
        self.assertIn("QwErTy9876", messages[0])

    def test_grouping_chunks_at_configured_limit(self):
        now = 1_800_000_000.0
        findings = [{"code": f"Code{i:08d}", "ts": now, "sources": ["rss"]} for i in range(3)]
        messages = radar._telegram_messages(findings, now, 300)
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message) <= 300 for message in messages))


class AggregateTests(unittest.TestCase):
    def test_freshness_dedup_and_override(self):
        now = 1_800_000_000.0
        items = [
            Item("reddit_arctic:r/ClaudeCode", "https://claude.ai/referral/AbCdEf1234", now - 120, url="u1"),
            Item("telegram:chan", "https://claude.ai/referral/AbCdEf1234", now - 60, url="u2"),
            Item("reddit_arctic:r/ClaudeCode", "https://claude.ai/referral/QwErTy9876", now - 3 * 3600, url="u3"),
            Item("directory:claudecoworkcourse", "https://claude.ai/referral/E8rPB6nmxA", now - 5 * 3600, strict=True),
            Item("hackernews", "https://claude.ai/referral/zzzztestnotreal", now - 10),
        ]
        cands = radar.aggregate_items(items, now, max_age_minutes=30)
        self.assertEqual(sorted(cands), ["AbCdEf1234", "E8rPB6nmxA"])
        rec = cands["AbCdEf1234"]
        self.assertEqual(rec["ts"], now - 120)
        self.assertEqual(rec["url"], "u1")
        self.assertEqual(rec["sources"], ["reddit_arctic:r/ClaudeCode", "telegram:chan"])
        self.assertEqual(cands["E8rPB6nmxA"]["sources"], ["directory:claudecoworkcourse"])

    def test_undated_skipped_unless_allowed(self):
        now = 1_800_000_000.0
        item = Item("some_source", "https://claude.ai/referral/AbCdEf1234", None)
        self.assertEqual(radar.aggregate_items([item], now), {})
        self.assertIn("AbCdEf1234", radar.aggregate_items([item], now, allow_undated=True))


if __name__ == "__main__":
    unittest.main()
