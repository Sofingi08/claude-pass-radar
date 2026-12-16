"""Extract, normalize, and filter Claude guest-pass referral links from raw text."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from urllib.parse import unquote


ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_STRIKE_RE = re.compile(r"<(s|del|strike)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_MD_STRIKE_RE = re.compile(r"~~.*?~~", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_REFERRAL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?claude\.ai/(?:referral|invite)/([A-Za-z0-9_-]{6,64})",
    re.IGNORECASE,
)
_ENCODED_RE = re.compile(
    r"claude\.ai(?:%2f|/)(?:referral|invite)(?:%2f|/)([A-Za-z0-9_-]{6,64})",
    re.IGNORECASE,
)

PLACEHOLDER_CODES = {
    "example",
    "examples",
    "yourcode",
    "your_code",
    "your-code",
    "referralcode",
    "referral_code",
    "referral-code",
    "alphanumericstring",
    "placeholder",
    "abcdef",
    "abcdefg",
    "abcdefgh",
    "123456",
    "1234567",
    "12345678",
    "123456789",
    "1234567890",
    "test123",
    "test1234",
    "testcode",
    "sample",
    "sampl",
    "xxxxxx",
    "xxxxxxx",
    "xxxxxxxx",
    "xxxxxxxxxx",
    "redacted",
    "insertcode",
    "insert-code",
}

PLACEHOLDER_SUBSTRINGS = (
    "example",
    "placeholder",
    "yourcode",
    "your_code",
    "your-code",
    "redacted",
    "insertcode",
    "notreal",
    "notareferral",
    "referralcode",
    "samplecode",
    "dummy",
    "test",
    "xxxx",
    "zzzz",
)


@dataclass
class Item:
    """One raw record fetched from a source before link extraction."""

    source: str
    text: str
    ts: float | None = None
    url: str = ""
    author: str = ""
    strict: bool = False
    extra_sources: list[str] = field(default_factory=list)


def clean_text(raw: object) -> str:
    """Turn HTML/markdown-ish source text into plain text, dropping struck-out offers."""
    if raw is None:
        return ""
    s = str(raw)
    s = s.replace("\\/", "/").replace("\\u0026", "&")
    s = html.unescape(s)
    s = _SCRIPT_STYLE_RE.sub(" ", s)
    s = _STRIKE_RE.sub(" ", s)
    s = _MD_STRIKE_RE.sub(" ", s)
    s = _TAG_RE.sub(" ", s)
    s = ZERO_WIDTH_RE.sub("", s)
    return s


def _has_two_categories(code: str) -> bool:
    cats = 0
    if any(c.isupper() for c in code):
        cats += 1
    if any(c.islower() for c in code):
        cats += 1
    if any(c.isdigit() for c in code):
        cats += 1
    return cats >= 2


def is_plausible_code(code: str, strict: bool = False) -> bool:
    """Reject obvious placeholder/test codes."""
    if not (6 <= len(code) <= 64):
        return False
    low = code.lower()
    if low in PLACEHOLDER_CODES:
        return False
    if any(bad in low for bad in PLACEHOLDER_SUBSTRINGS):
        return False
    if len(set(low)) < 3:
        return False
    if re.fullmatch(r"(.)\1+", low):
        return False
    # Long runs of the same character (e.g. "xxxxxx", "aaaaaa").
    if re.search(r"(.)\1{4,}", low):
        return False
    if strict and not _has_two_categories(code):
        return False
    return True


def extract_codes(raw: object, strict: bool = False) -> list[str]:
    """Return unique plausible referral codes found in raw text."""
    s = clean_text(raw)
    found: list[str] = []
    seen: set[str] = set()

    def add(code: str) -> None:
        if code in seen:
            return
        if not is_plausible_code(code, strict=strict):
            return
        seen.add(code)
        found.append(code)

    for match in _REFERRAL_RE.finditer(s):
        add(match.group(1))
    if "%2f" in s.lower():
        for match in _ENCODED_RE.finditer(s):
            add(match.group(1))
    # Catch percent-encoded URLs as a whole too.
    if "%2f" in s.lower() or "%3a" in s.lower():
        decoded = unquote(s)
        for match in _REFERRAL_RE.finditer(decoded):
            add(match.group(1))
    return found


def code_snippet(raw: object, code: str, radius: int = 100) -> str:
    """Compact plain-text context around a referral link."""
    s = " ".join(clean_text(raw).split())
    idx = s.lower().find(code.lower())
    if idx < 0:
        return s[: radius * 2]
    start = max(0, idx - radius)
    end = min(len(s), idx + len(code) + radius)
    window = s[start:end].strip()
    if start > 0:
        window = "…" + window
    if end < len(s):
        window = window + "…"
    return window[:240]
