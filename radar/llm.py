"""Everything that calls Claude: triage, full evaluation, watched-page changes."""
import logging
import os
from typing import Literal, Optional

import anthropic
import yaml
from pydantic import BaseModel

from .db import ROOT, record_usage, today

log = logging.getLogger("radar")

MODEL = os.environ.get("RADAR_MODEL") or "claude-opus-5-5"
EFFORT = os.environ.get("RADAR_EFFORT") or "low"  # extraction/classification does well at low effort
# Server-side refusal fallback is available on Opus / Sonnet / Fable, not on Haiku.
USE_FALLBACK = not MODEL.startswith("claude-haiku")

_client = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


def profile_text() -> str:
    return (ROOT / "config" / "profile.yaml").read_text(encoding="utf-8")


def _create(**kwargs):
    if USE_FALLBACK:
        return client().beta.messages.create(
            betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    return client().messages.create(**kwargs)


def _parse(system: str, user: str, schema: type[BaseModel], max_tokens: int = 16000, purpose: str = "other"):
    kwargs = dict(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": EFFORT},
    )
    if USE_FALLBACK:
        resp = client().beta.messages.parse(  # parse() validates against the schema
            betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    else:
        resp = client().messages.parse(**kwargs)
    record_usage(purpose, resp.model, resp.usage)
    if resp.stop_reason == "refusal":
        log.warning("model declined a request; skipping it")
        return None
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("model output hit max_tokens; raise max_tokens for this call")
    return resp.parsed_output


# ---------------------------------------------------------------- triage

class TriageItem(BaseModel):
    id: int
    keep: bool
    reason: str


class TriageResult(BaseModel):
    items: list[TriageItem]


TRIAGE_SYSTEM = """You screen opportunity announcements for one person. Their profile:

{profile}

For each item (title + short summary) decide keep=true if it could plausibly be worth this
person's attention: something they can apply to or join (scholarship, internship, fellowship,
grant, hackathon, competition, research programme, conference/travel grant, accelerator,
credits programme, award, open-source programme) that fits their field or goals and that a
Nigerian final-year CS undergraduate might be eligible for.

keep=false for: news articles that are not an opportunity, clearly ineligible programmes
(e.g. citizens of one other country only, professionals with 5+ years experience, PhD holders),
fields unrelated to tech/science/entrepreneurship, paid courses or pay-to-apply schemes.
When unsure, keep it - a later step reads the full page. Reason: under 12 words."""


def triage(items: list[dict]) -> dict[int, TriageItem]:
    """items: [{id, title, summary, source}] -> {id: TriageItem}. Runs in batches of 40."""
    system = TRIAGE_SYSTEM.format(profile=profile_text())
    out: dict[int, TriageItem] = {}
    for i in range(0, len(items), 40):
        batch = items[i:i + 40]
        listing = "\n\n".join(
            f"[id {it['id']}] ({it['source']}) {it['title']}\n{it['summary'] or '(no summary)'}" for it in batch)
        result = _parse(system, f"Screen these {len(batch)} items. Return one entry per id.\n\n{listing}",
                        TriageResult, purpose="triage")
        if result:
            out.update({t.id: t for t in result.items})
    return out


# ---------------------------------------------------------------- evaluation

Category = Literal["funding", "hackathon", "credits", "scholarship", "research", "internship",
                   "fellowship", "conference", "learning", "open_source", "publication", "visibility", "other"]


class Evaluation(BaseModel):
    is_opportunity: bool
    title: str
    organization: str
    category: Category
    deadline: Optional[str]          # ISO YYYY-MM-DD, null if not stated / rolling
    location: str
    eligibility: Literal["eligible", "likely", "unclear", "ineligible"]
    eligibility_note: str
    value: str                       # what you actually get
    score: int                       # 0-100 personal fit
    tier: Literal["high", "medium", "low"]
    why: list[str]                   # 2-4 short reasons
    next_step: str


EVAL_SYSTEM = """You evaluate one opportunity announcement for one person and decide whether
it deserves their time. Their profile:

{profile}

Today is {today}.

Fill every field from the announcement text:
- is_opportunity: false if the page is news or not something they can apply to or join.
- title: the programme's clean name (no "Apply now", no site name).
- deadline: the application deadline as YYYY-MM-DD. If only month/day is given, infer the year
  from context. null if none is stated or it is rolling.
- eligibility: check nationality/country, academic level (undergraduate final year),
  age, field, experience. "eligible" only when the text clearly allows them; "ineligible"
  when a stated rule excludes them; otherwise "likely" or "unclear". eligibility_note: the
  deciding rule in one sentence.
- value: concretely what they get (stipend amount, funding, prize, credits, travel...).
- score 0-100 for personal fit: alignment with their AI/ML/research/startup goals (25),
  eligibility and accessibility (20), financial or technical value (20), prestige (15),
  timing (10), long-term strategic value toward a funded MSc/PhD (10).
- tier: high (score >= 75 and not ineligible), medium (55-74), low otherwise.
- why: 2-4 short, specific reasons tied to their profile - not generic praise.
- next_step: the single most useful action, e.g. "Draft a 1-page research statement".
{feedback}"""


def _feedback_block(examples: list[dict]) -> str:
    if not examples:
        return ""
    lines = [f"- {'GOOD' if e['feedback'] == 'good' else 'NOT USEFUL'}: {e['title']} ({e['category']})"
             for e in examples]
    return ("\nThe person rated earlier recommendations - calibrate to their taste:\n" + "\n".join(lines))


def evaluate(title: str, url: str, source: str, text: str, feedback_examples: list[dict]) -> Evaluation | None:
    system = EVAL_SYSTEM.format(profile=profile_text(), today=today().isoformat(),
                                feedback=_feedback_block(feedback_examples))
    user = f"Source: {source}\nURL: {url}\nListed title: {title}\n\nAnnouncement text:\n{text}"
    return _parse(system, user, Evaluation, purpose="evaluate")


# ---------------------------------------------------------------- live web search

SEARCH_EFFORT = os.environ.get("RADAR_SEARCH_EFFORT") or "medium"  # finding things rewards more effort

REPORT_TOOL = {
    "name": "report_opportunities",
    "description": "Report the opportunities you found. Call this exactly once, after you finish searching.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["opportunities"],
        "properties": {"opportunities": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["title", "url", "summary"],
            "properties": {
                "title": {"type": "string", "description": "Programme name"},
                "url": {"type": "string", "description": "Official page or the announcement you read"},
                "summary": {"type": "string", "description": "Who it's for, what you get, deadline if known"},
            },
        }}},
    },
}

SEARCH_SYSTEM = """You are a scout who finds opportunities for one person on the open web. Their profile:

{profile}

Today is {today}.

Search the web thoroughly, the way a well-connected friend would: official programme pages,
government and ministry sites (including Nigerian federal and state bodies), university pages,
company careers/developer pages, foundations, and opportunity aggregators. Use several different
queries and phrasings. Focus on opportunities that are OPEN NOW or OPENING SOON (deadline after
today), recently announced, and plausibly open to a Nigerian final-year CS undergraduate.

Skip: expired programmes, paid courses, pay-to-apply schemes, things clearly closed to them.
Prefer the official URL over an aggregator when you can find it.

When finished, call report_opportunities once with everything worth a look (up to 15 items).
If you find nothing suitable, call it with an empty list."""


def web_search(brief: str, max_searches: int = 5) -> list[dict]:
    """Have Claude search the live web for opportunities matching `brief`.
    Returns [{title, url, summary}]."""
    tools = [
        {"type": "web_search_20260318", "name": "web_search", "max_uses": max_searches,
         "response_inclusion": "excluded",
         "user_location": {"type": "approximate", "country": "NG", "timezone": "Africa/Lagos"}},
        REPORT_TOOL,
    ]
    system = SEARCH_SYSTEM.format(profile=profile_text(), today=today().isoformat())
    messages = [{"role": "user", "content": f"Find opportunities for this search brief:\n{brief}"}]
    container = None
    for _ in range(6):  # resume server-side pauses, but never loop forever
        kwargs = dict(model=MODEL, max_tokens=16000, system=system, messages=messages, tools=tools,
                      output_config={"effort": SEARCH_EFFORT})
        if container:
            kwargs["container"] = container
        resp = _create(**kwargs)
        record_usage("search", resp.model, resp.usage)
        if getattr(resp, "container", None):
            container = resp.container.id
        if resp.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp.content})
    usage = getattr(resp.usage, "server_tool_use", None)
    log.info("web search '%s': %s searches, stop=%s", brief[:50],
             getattr(usage, "web_search_requests", "?"), resp.stop_reason)
    if resp.stop_reason == "refusal":
        return []
    for block in resp.content:
        if block.type == "tool_use" and block.name == "report_opportunities":
            items = block.input.get("opportunities", []) if isinstance(block.input, dict) else []
            return [i for i in items if isinstance(i, dict) and str(i.get("url", "")).startswith("http")]
    log.warning("web search ended without a report (stop=%s)", resp.stop_reason)
    return []


# ---------------------------------------------------------------- watched pages

class WatchChange(BaseModel):
    meaningful: bool         # false for cosmetic changes (dates of blog posts, counters, menus)
    applications_open: Literal["yes", "no", "unclear"]
    summary: str             # one or two sentences: what changed and what to do


def watch_change(name: str, old: str, new: str) -> WatchChange | None:
    system = ("You compare two versions of a programme's web page for a student watching for the "
              "next application round. Decide if the change matters to an applicant (new cohort, "
              "applications opened/closed, new deadline, new eligibility).")
    user = f"Programme: {name}\n\n=== BEFORE ===\n{old}\n\n=== NOW ===\n{new}"
    return _parse(system, user, WatchChange, max_tokens=4000, purpose="watch")
