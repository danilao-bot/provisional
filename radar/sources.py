"""Collecting candidates from feeds, Devpost and watched pages."""
import hashlib
import html
import json
import logging
import re
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser

import feedparser

log = logging.getLogger("radar")
UA = "Mozilla/5.0 (compatible; OpportunityRadar/1.0; personal use)"
PAGE_TEXT_LIMIT = 24_000  # characters of article text sent to the model


@dataclass
class Candidate:
    url: str
    title: str
    source: str
    published: str | None
    summary: str


def http_get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "iframe"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip_depth += 1
        elif tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "tr", "div"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(raw: str) -> str:
    p = _TextExtractor()
    p.feed(raw)
    text = html.unescape("".join(p.parts))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def page_text(url: str) -> str:
    """Readable text of a page. Long pages keep only the first PAGE_TEXT_LIMIT characters,
    which is where an announcement's details (eligibility, benefits, deadline) normally are."""
    raw = http_get(url).decode("utf-8", errors="replace")
    text = html_to_text(raw)
    if len(text) > PAGE_TEXT_LIMIT:
        text = text[:PAGE_TEXT_LIMIT] + "\n[... page continues ...]"
    return text


def fetch_rss(name: str, url: str, pages: int = 1) -> list[Candidate]:
    out = []
    for page in range(1, pages + 1):
        feed_url = url if page == 1 else f"{url}{'&' if '?' in url else '?'}paged={page}"
        try:
            feed = feedparser.parse(http_get(feed_url))
        except Exception as e:  # one broken source must not stop the run
            log.warning("feed %s page %d failed: %s", name, page, e)
            break
        if not feed.entries:
            break
        for e in feed.entries:
            if not e.get("link") or not e.get("title"):
                continue
            summary = html_to_text(e.get("summary", ""))[:1200]
            out.append(Candidate(e.link, html.unescape(e.title), name, e.get("published"), summary))
    return out


def fetch_devpost(pages: int = 2) -> list[Candidate]:
    out = []
    for page in range(1, pages + 1):
        url = f"https://devpost.com/api/hackathons?status[]=upcoming&status[]=open&order_by=recently-added&page={page}"
        try:
            data = json.loads(http_get(url))
        except Exception as e:
            log.warning("devpost page %d failed: %s", page, e)
            break
        for h in data.get("hackathons", []):
            if h.get("invite_only"):
                continue
            prize = re.sub(r"<[^>]+>", "", h.get("prize_amount") or "")
            themes = ", ".join(t["name"] for t in h.get("themes", []))
            loc = (h.get("displayed_location") or {}).get("location", "")
            summary = (f"Hackathon by {h.get('organization_name')}. Location: {loc}. "
                       f"Submission period: {h.get('submission_period_dates')} ({h.get('time_left_to_submission')}). "
                       f"Prizes: {prize}. Themes: {themes}. Registrations: {h.get('registrations_count')}.")
            out.append(Candidate(h["url"], h["title"], "Devpost", None, summary))
    return out


def content_hash(url: str) -> tuple[str, str]:
    text = page_text(url)
    return hashlib.sha256(text.encode()).hexdigest(), text
