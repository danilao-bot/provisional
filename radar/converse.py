"""Rule-based conversation. No AI: patterns, fuzzy name matching and a little memory.

How a message is understood, in order:
  1. Menu buttons (exact text)
  2. An answer to a question the bot just asked (yes/no, "what would you do differently?")
  3. Intents: status updates ("I applied to DAAD"), documents ("my SOP is done"),
     questions ("what's due this week?"), browsing ("show me scholarships"), web search
     ("find remote ML internships"), progress, small talk, mood, wins/logs
  4. Weekly check-in answer, if one is open
  5. A friendly "I didn't catch that" with suggestions
"""
import json
import logging
import os
import random
import re
import threading
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

import yaml

from . import telegram
from .db import ACTIVE, ROOT, connect, days_left, get, kv_get, kv_set, now, set_status, spend, today
from .present import (CATEGORY_ICON, card, card_buttons, deadline_label, doc_config, doc_ready, missing_docs,
                      one_liner, progress_bar)
from .telegram import esc

log = logging.getLogger("radar")
LAGOS = timezone(timedelta(hours=1))
Reply = str | list[tuple[str, list | None]]

# ------------------------------------------------------------------ vocabulary

CATEGORY_WORDS = {
    "scholarship": ["scholarship", "scholarships", "masters", "master's", "msc", "postgrad", "phd", "funded degree"],
    "internship": ["internship", "internships", "intern", "job", "jobs", "role", "roles", "placement"],
    "funding": ["grant", "grants", "funding", "fund", "seed", "accelerator", "accelerators", "startup money",
                "investment", "pitch"],
    "hackathon": ["hackathon", "hackathons", "competition", "competitions", "challenge", "challenges", "contest"],
    "research": ["research", "summer school", "summer schools", "lab", "labs"],
    "fellowship": ["fellowship", "fellowships"],
    "credits": ["credit", "credits", "gpu", "cloud", "api credits", "compute"],
    "conference": ["conference", "conferences", "travel grant", "travel grants", "summit", "summits"],
    "open_source": ["open source", "open-source", "gsoc", "outreachy", "mentorship"],
    "learning": ["course", "courses", "certification", "certifications", "bootcamp", "training"],
    "publication": ["paper", "papers", "publication", "call for papers", "journal"],
    "visibility": ["speaking", "ambassador", "ambassadors", "writing", "blog"],
}

DOC_WORDS = {  # longest phrases are tried first
    "sop": ["statement of purpose", "motivation letter", "sop"],
    "tech_cv": ["technical cv", "tech cv", "resume", "résumé"],
    "cv": ["academic cv", "curriculum vitae", "cv"],
    "personal_statement": ["personal statement"],
    "research_statement": ["research statement", "research proposal", "proposal"],
    "transcript": ["transcripts", "transcript", "results"],
    "references": ["recommendation letters", "recommendation letter", "reference letters", "reference letter",
                   "recommendations", "references", "referees", "referee", "lors", "lor"],
    "portfolio": ["portfolio", "github", "linkedin"],
    "pitch_deck": ["pitch deck", "deck"],
    "business_plan": ["business plan", "one pager", "one-pager"],
    "english_test": ["ielts", "toefl", "english test", "moi letter", "english proficiency"],
    "passport": ["international passport", "passport"],
}

STOP = set("""a an the to for of in on at my me i im i'm it its is are was be been this that with and or
program programme programmes programs opportunity application apply applied 2026 2027 2028 one""".split())
# Words that appear in many programme names; they can't identify one on their own.
GENERIC = set("""foundation university fellowship internship internships scholarship scholarships award awards grant
grants summer school global international africa african young youth student students initiative challenge
competition hackathon conference master masters msc phd research ai programme program fund open joint""".split())

YES = re.compile(r"^(y|ya|yah|yeah|yea|yes|yep|yup|sure|ok|okay|alright|please|pls|do it|go ahead|of course|"
                 r"absolutely|definitely|why not|sounds good)\b")
NO = re.compile(r"^(n|no|nope|nah|not now|no thanks|no thank you|skip|cancel|never ?mind|nevermind|leave it)\b")


# ------------------------------------------------------------------ helpers

def normalize(text: str) -> str:
    t = text.lower().strip()
    t = t.replace("’", "'").replace("‘", "'")
    for a, b in (("what's", "what is"), ("whats", "what is"), ("i'm", "i am"), ("im ", "i am "),
                 ("i've", "i have"), ("ive ", "i have "), ("didn't", "did not"), ("didnt", "did not"),
                 ("haven't", "have not"), ("havent", "have not"), ("isn't", "is not"), ("isnt", "is not"),
                 ("don't", "do not"), ("dont", "do not"), ("can't", "cannot"), ("cant", "cannot"),
                 ("it's", "it is"), ("that's", "that is"), ("how's", "how is"), ("u ", "you "),
                 ("pls", "please"), ("plz", "please"), ("thx", "thanks"), ("tnx", "thanks")):
        t = t.replace(a, b)
    t = re.sub(r"[^\w#@:/.\-' ]+", " ", t)      # drop emoji and most punctuation
    return re.sub(r"\s+", " ", t).strip(" .")


def pick(*options: str) -> str:
    return random.choice(options)


def profile() -> dict:
    return yaml.safe_load((ROOT / "config" / "profile.yaml").read_text(encoding="utf-8")) or {}


def first_name() -> str:
    return (profile().get("name") or "").split(" ")[0] or "there"


def lagos_now() -> datetime:
    return datetime.now(LAGOS)


def part_of_day() -> str:
    h = lagos_now().hour
    return "morning" if 5 <= h < 12 else "afternoon" if h < 17 else "evening" if h < 22 else "night"


def remember(conn, rows):
    """Short-term memory: what was just shown, so "it" / "the first one" work next message."""
    kv_set(conn, "ctx:last_ids", json.dumps([r["id"] for r in rows][:15]))


def last_ids(conn) -> list[int]:
    try:
        return json.loads(kv_get(conn, "ctx:last_ids") or "[]")
    except json.JSONDecodeError:
        return []


def set_pending(conn, kind: str, opp_id: int | None = None, hours: int = 24, **extra):
    expires = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    kv_set(conn, "ctx:pending", json.dumps({"kind": kind, "opp_id": opp_id, "expires": expires, **extra}))


def get_pending(conn) -> dict | None:
    raw = kv_get(conn, "ctx:pending")
    if not raw:
        return None
    p = json.loads(raw)
    if datetime.fromisoformat(p["expires"]) < datetime.now(timezone.utc):
        kv_set(conn, "ctx:pending", "")
        return None
    return p


def clear_pending(conn):
    kv_set(conn, "ctx:pending", "")


def journal(conn, kind: str, text: str):
    conn.execute("INSERT INTO journal(created_at,kind,text) VALUES(?,?,?)", (now(), kind, text))
    conn.commit()


def open_rows(conn, where: str = "", args: tuple = ()):
    return conn.execute("SELECT * FROM opportunities WHERE status='evaluated' AND tier IN ('high','medium') "
                        f"{where} ORDER BY score DESC", args).fetchall()


def as_cards(conn, rows, intro: str | None = None) -> list:
    remember(conn, rows)
    msgs = [(intro, None)] if intro else []
    return msgs + [(card(r, i, conn), card_buttons(r)) for i, r in enumerate(rows)]


# ------------------------------------------------------------------ finding the opportunity someone means

ORDINALS = {"first": 0, "1st": 0, "top": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3,
            "fifth": 4, "5th": 4, "last": -1}


def tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in STOP and len(w) > 1}


def find_opps(conn, phrase: str) -> list:
    """Opportunities the phrase most likely refers to, best first. Empty if nothing fits."""
    phrase = phrase.strip(" .!?").removeprefix("the ").strip()
    m = re.search(r"#?\b(\d{1,5})\b", phrase)
    if m and (phrase.startswith("#") or phrase.isdigit()):
        r = get(conn, int(m.group(1)))
        return [r] if r else []
    ids = last_ids(conn)
    if re.fullmatch(r"(it|that|this|that one|this one|them|the one|that programme|that program)", phrase) and ids:
        r = get(conn, ids[0])
        return [r] if r else []
    for word, idx in ORDINALS.items():
        if re.fullmatch(rf"{word}( one)?", phrase) and ids:
            try:
                r = get(conn, ids[idx])
                return [r] if r else []
            except IndexError:
                return []
    want = tokens(phrase)
    if not want:
        return []
    distinctive = want - GENERIC
    rows = conn.execute("SELECT * FROM opportunities WHERE score IS NOT NULL AND status NOT IN ('dropped')"
                        ).fetchall()
    scored = []
    for r in rows:
        hay = f"{r['title']} {r['organization'] or ''}".lower()
        have = tokens(hay)
        if distinctive:   # "Mastercard Foundation" must match on "mastercard", not "foundation"
            if not distinctive & have:
                continue
            overlap = len(distinctive & have) / len(distinctive)
        else:
            overlap = len(want & have) / len(want)
        fuzzy = SequenceMatcher(None, phrase, r["title"].lower()).ratio()
        acronym = "".join(w[0] for w in re.findall(r"[A-Za-z]+", r["title"]) if w[0].isupper()).lower()
        bonus = 0.3 if phrase.replace(" ", "") in (acronym, (r["organization"] or "").lower().replace(" ", "")) else 0
        s = max(overlap, fuzzy) + bonus + (0.05 if r["status"] in ACTIVE else 0)
        if s >= 0.5:
            scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    if len(scored) > 1 and scored[0][0] - scored[1][0] >= 0.2:
        return [scored[0][1]]
    return [r for _, r in scored[:4]]


def resolve(conn, phrase: str, action: str, verb: str):
    """(row, None) when clear; (None, reply) when unclear or not found."""
    found = find_opps(conn, phrase)
    if len(found) == 1:
        return found[0], None
    if not found:
        return None, (f"I couldn't find <b>{esc(phrase)}</b> in your radar. "
                      "Try its number (like <code>#12</code>) or a word from its name. "
                      "Tap 📋 My applications to see what I'm tracking.")
    buttons = [[{"text": f"#{r['id']} {r['title'][:40]}", "callback_data": f"pick:{action}:{r['id']}"}]
               for r in found]
    return None, [(f"Which one did you {verb}?", buttons)]


# ------------------------------------------------------------------ actions

def do_status(conn, row, status: str) -> Reply:
    old = row["status"]
    set_status(conn, row["id"], status)
    row = get(conn, row["id"])
    remember(conn, [row])
    title = esc(row["title"])
    if status == "shortlisted":
        missing_keys = [k for k in doc_config()["requirements"].get(row["category"] or "other", [])
                        if not doc_ready(conn, k)]
        msg = pick(f"⭐ Added <b>{title}</b> to your shortlist.", f"⭐ Good choice. <b>{title}</b> is on your list.",
                   f"⭐ Shortlisted <b>{title}</b>. Let's get it done.")
        msg += f"\n{deadline_label(row)}. I'll remind you at 30, 14, 7, 3 and 1 days out."
        if row["next_step"]:
            msg += f"\n➜ First step: {esc(row['next_step'])}"
        if missing_keys:
            labels = doc_config()["documents"]
            msg += "\n\nFor this you'll need these. Tap any that are already ready:"
            buttons = [[{"text": f"✅ {labels[k][:30]}", "callback_data": f"doc:{k}"}] for k in missing_keys[:6]]
            return [(msg, buttons)]
        return msg + "\n\n📄 Your documents for this are all ready. Nice!"
    if status == "preparing":
        missing = missing_docs(row["category"], conn)
        return (pick(f"✍️ Marked <b>{title}</b> as in progress.", f"✍️ On it. <b>{title}</b> is now in preparation.")
                + f"\n{deadline_label(row)}"
                + (f"\n📄 Still to prepare: {esc(' · '.join(missing))}" if missing else "\n📄 Documents ready ✅"))
    if status == "applied":
        set_pending(conn, "followup", row["id"])
        month = conn.execute("SELECT COUNT(*) FROM opportunities WHERE status IN ('applied','accepted','rejected') "
                             "AND status_changed_at >= date('now','start of month')").fetchone()[0]
        from .pipeline import monthly_goal
        goal = monthly_goal()
        cheer = pick("Nice one 📨", "Submitted! 📨 That's how it's done.", "📨 Done, and that's one more shot on goal.",
                     "📨 Sent. Proud of you.")
        tail = (f"That's {month} of {goal} this month. 🎯 Goal reached!" if month >= goal
                else f"That's {month} of {goal} this month.")
        return [(f"{cheer} <b>{title}</b> is marked as applied.\n{tail}\n\n"
                 "Want me to remind you to follow up in 3 weeks if you haven't heard back?",
                 [[{"text": "⏰ Yes, remind me", "callback_data": f"fu:yes:{row['id']}"},
                   {"text": "No thanks", "callback_data": f"fu:no:{row['id']}"}]])]
    if status == "accepted":
        journal(conn, "win", f"Accepted: {row['title']}")
        return pick(f"🎉🎉 CONGRATULATIONS! You got into <b>{title}</b>! I've logged it as a win. "
                    "This goes straight into your 2027 report.",
                    f"🏆 YES! <b>{title}</b>: accepted! Logged as a win. Take a moment to enjoy this one.")
    if status == "rejected":
        set_pending(conn, "lesson", row["id"], hours=72)
        return (pick(f"That's tough news about <b>{title}</b>. 💙 Rejections are part of the numbers game, "
                     "and every strong profile has a pile of them.",
                     f"Sorry about <b>{title}</b>. 💙 It stings, but it doesn't define you. "
                     "Most people who win big apply to a lot.")
                + "\n\nIf you want: what's one thing you'd do differently next time? Just reply and I'll save it "
                  "to your lessons. Or say <i>skip</i>.")
    if status == "withdrawn":
        return f"Okay, marked <b>{title}</b> as withdrawn."
    if status == "skipped":
        return pick(f"👋 Skipped <b>{title}</b>. I won't bring it up again.",
                    f"Got it. <b>{title}</b> is off your radar.")
    return f"#{row['id']} {title} → {status}"


def status_from_text(conn, phrase: str, status: str, verb: str) -> Reply | None:
    if not find_opps(conn, phrase) and status in ("applied", "accepted", "rejected"):
        return outside_radar(conn, phrase, status)
    row, problem = resolve(conn, phrase, status, verb)
    if problem:
        return problem
    return do_status(conn, row, status)


def outside_radar(conn, phrase: str, status: str) -> Reply:
    """Something you found yourself: not tracked as an opportunity, but it still goes in your record."""
    thing = phrase.strip(" .!?")
    if status == "applied":
        journal(conn, "log", f"Applied to {thing}")
        return pick(f"📨 Nice, you applied to <b>{esc(thing)}</b>! It isn't one I'm tracking, so I've logged it in "
                    "your journal. Every application counts.",
                    f"📨 Logged: applied to <b>{esc(thing)}</b>. Found it yourself? Love that.")
    if status == "accepted":
        journal(conn, "win", f"Won/accepted: {thing}")
        return pick(f"🏆 HUGE! <b>{esc(thing)}</b>. Logged as a win. This goes in your 2027 report. 🎉",
                    f"🎉 Let's GO! <b>{esc(thing)}</b> is saved to your wins. Proud of you.")
    set_pending(conn, "lesson", None, hours=72)
    journal(conn, "log", f"Rejected: {thing}")
    return (f"Sorry about <b>{esc(thing)}</b>. 💙 It stings, but it's part of the process.\n\n"
            "What's one thing you'd do differently next time? Reply and I'll save it, or say <i>skip</i>.")


def doc_reply(conn, key: str, ready: bool) -> str:
    labels = doc_config()["documents"]
    kv_set(conn, f"doc:{key}", "ready" if ready else "")
    if not ready:
        return f"❌ Noted: <b>{esc(labels[key])}</b> isn't ready yet. I'll keep flagging it on cards that need it."
    unblocked = conn.execute(
        f"SELECT * FROM opportunities WHERE status IN ('evaluated','shortlisted','preparing') "
        "ORDER BY score DESC").fetchall()
    newly_ready = [r for r in unblocked if key in doc_config()["requirements"].get(r["category"] or "other", [])
                   and not missing_docs(r["category"], conn)]
    left = [labels[k] for k in labels if not doc_ready(conn, k)]
    msg = pick(f"✅ <b>{esc(labels[key])}</b>: ready. Great work.", f"✅ Marked <b>{esc(labels[key])}</b> as ready. 💪",
               f"✅ <b>{esc(labels[key])}</b> done. One less thing.")
    if newly_ready:
        names = ", ".join(esc(r["title"]) for r in newly_ready[:3])
        msg += f"\nThat completes your documents for: {names}" + (" and more." if len(newly_ready) > 3 else ".")
    msg += f"\n{len(left)} documents left to prepare." if left else "\n🎉 Every document on your list is ready!"
    return msg


def docs_overview(conn) -> str:
    labels = doc_config()["documents"]
    ready = [k for k in labels if doc_ready(conn, k)]
    lines = [f"📄 <b>Your documents</b>  {progress_bar(len(ready), len(labels))}"]
    lines += [f"{'✅' if k in ready else '❌'} {esc(v)}" for k, v in labels.items()]
    lines.append("\nJust tell me when something's done, e.g. <i>my SOP is ready</i> or <i>got my transcript</i>.")
    return "\n".join(lines)


def docs_for(conn, row) -> str:
    labels = doc_config()["documents"]
    keys = doc_config()["requirements"].get(row["category"] or "other", [])
    if not keys:
        return f"<b>{esc(row['title'])}</b> usually needs no special documents. Just apply!"
    lines = [f"📄 For <b>{esc(row['title'])}</b> you'll typically need:"]
    lines += [f"{'✅' if doc_ready(conn, k) else '❌'} {esc(labels[k])}" for k in keys]
    return "\n".join(lines) + "\n\n<i>Always double-check the official page; requirements vary.</i>"


def deadlines_reply(conn, days: int = 14, label: str = "the next two weeks") -> Reply:
    rows = [r for r in conn.execute("SELECT * FROM opportunities WHERE status IN "
                                    "('evaluated','shortlisted','preparing') AND deadline IS NOT NULL "
                                    "ORDER BY deadline").fetchall()
            if 0 <= (days_left(r) or -1) <= days and (r["status"] != "evaluated" or r["tier"] == "high")]
    if not rows:
        return pick(f"Nothing closing in {label}. 😌 Good time to get ahead on documents. Tap 📄 Docs.",
                    f"You're clear for {label}. No deadlines. Maybe pick something new? Tap 🎯 Today.")
    remember(conn, rows)
    mine = [r for r in rows if r["status"] != "evaluated"]
    lines = [f"⏰ <b>{len(rows)} deadline{'s' if len(rows) != 1 else ''} in {label}</b>"]
    for r in rows:
        missing = missing_docs(r["category"], conn)
        tag = "" if r["status"] == "evaluated" else f" [{r['status']}]"
        lines.append(f"• <b>{esc(r['title'])}</b>{tag}: {deadline_label(r)}"
                     + (f"\n   📄 still need {esc(', '.join(missing[:2]))}" if missing and r["status"] != "evaluated"
                        else ""))
    if not mine:
        lines.append("\nThese are strong matches you haven't shortlisted yet. Say <i>shortlist the first one</i>.")
    return "\n".join(lines)


def mine_reply(conn) -> str:
    rows = conn.execute(f"SELECT * FROM opportunities WHERE status IN ({','.join('?' * len(ACTIVE))}) "
                        "ORDER BY CASE status WHEN 'preparing' THEN 0 WHEN 'shortlisted' THEN 1 ELSE 2 END, deadline",
                        ACTIVE).fetchall()
    if not rows:
        return ("You're not pursuing anything yet. Tap 🎯 Today to see the best open opportunities, "
                "then say <i>shortlist the first one</i>.")
    remember(conn, rows)
    icons = {"shortlisted": "⭐", "preparing": "✍️", "applied": "📨"}
    groups = {}
    for r in rows:
        groups.setdefault(r["status"], []).append(r)
    lines = ["📋 <b>Your applications</b>"]
    for status in ("preparing", "shortlisted", "applied"):
        if status in groups:
            lines.append(f"\n{icons[status]} <b>{status.title()}</b>")
            lines += [f"#{r['id']} {esc(r['title'])} · {deadline_label(r) if status != 'applied' else 'waiting'}"
                      for r in groups[status]]
    lines.append("\nUpdate me naturally, e.g. <i>I applied to #12</i> or <i>working on the DAAD one</i>.")
    return "\n".join(lines)


def today_reply(conn) -> Reply:
    from .pipeline import pick_top
    rows = open_rows(conn)
    if not rows:
        return pick("Nothing open in your radar right now. The daily search runs at 6am. "
                    "Or ask me to <i>find</i> something, e.g. <i>find AI research internships</i>.",
                    "Your radar is empty at the moment. Want me to search? Try <i>find funded MSc in Germany</i>.")
    top = pick_top(rows)
    intro = pick(f"Here are your top {len(top)} right now 👇", f"Best open opportunities for you 👇",
                 f"These are the strongest matches 👇")
    others = len(rows) - len(top)
    out = as_cards(conn, top, intro)
    if others:
        out.append((f"…plus {others} more. Say <i>show me scholarships</i>, <i>internships</i>, <i>grants</i>, "
                    "etc. to browse by type.", None))
    return out


def category_reply(conn, cat: str) -> Reply:
    rows = open_rows(conn, "AND category=?", (cat,))
    icon = CATEGORY_ICON.get(cat, "✨")
    name = cat.replace("_", " ")
    if not rows:
        return [(f"{icon} No open {name} opportunities in your radar right now.",
                 [[{"text": f"🔎 Search the web for {name}", "callback_data": f"search:{cat}"}]])]
    remember(conn, rows)
    if len(rows) <= 3:
        return as_cards(conn, rows, f"{icon} <b>{len(rows)} open {name} opportunit{'y' if len(rows) == 1 else 'ies'}</b>")
    lines = [f"{icon} <b>{len(rows)} open {name} opportunities</b>, best first:"]
    lines += [one_liner(r) for r in rows[:12]]
    lines.append("\nSay <i>tell me about the first one</i> or <i>details on #12</i>.")
    return "\n".join(lines)


def progress_reply(conn) -> str:
    from .pipeline import checkin_streak, monthly_goal
    q = lambda sql: conn.execute(sql).fetchone()[0]
    month_apps = q("SELECT COUNT(*) FROM opportunities WHERE status IN ('applied','accepted','rejected') "
                   "AND status_changed_at >= date('now','start of month')")
    total_apps = q("SELECT COUNT(*) FROM opportunities WHERE status IN ('applied','accepted','rejected')")
    wins = q("SELECT COUNT(*) FROM journal WHERE kind='win'")
    accepted = q("SELECT COUNT(*) FROM opportunities WHERE status='accepted'")
    pipe = {s: q(f"SELECT COUNT(*) FROM opportunities WHERE status='{s}'") for s in ("shortlisted", "preparing", "applied")}
    labels = doc_config()["documents"]
    docs_ready = sum(doc_ready(conn, k) for k in labels)
    streak = checkin_streak(conn)
    goal = monthly_goal()
    mood = ("🔥 You're on fire." if month_apps >= goal else
            "💪 Solid pace." if month_apps >= goal / 2 else
            "🌱 Early days this month. One application this week would change the picture.")
    return (f"📊 <b>How you're doing</b>\n<code>"
            f"This month  {progress_bar(month_apps, goal)}\n"
            f"Documents   {progress_bar(docs_ready, len(labels))}</code>\n"
            f"Pipeline: ⭐ {pipe['shortlisted']} → ✍️ {pipe['preparing']} → 📨 {pipe['applied']}\n"
            f"All-time: {total_apps} applications · {accepted} accepted · {wins} wins logged\n"
            f"Check-in streak: {streak} week{'s' if streak != 1 else ''}\n\n{mood}")


def cost_reply(conn) -> str:
    d, ds = spend(conn, "date('now')")
    w, ws = spend(conn, "date('now','-7 days')")
    m, ms = spend(conn, "date('now','start of month')")
    return (f"💸 <b>What the radar has cost</b> (estimate)\n<code>Today       ${d:6.2f}  {ds} searches\n"
            f"Last 7 days ${w:6.2f}  {ws} searches\nThis month  ${m:6.2f}  {ms} searches</code>")


def help_reply() -> str:
    return ("I'm your opportunity radar. Talk to me normally. Things I understand:\n\n"
            "🔎 <i>find fully funded MSc in AI</i> · <i>search remote ML internships</i>\n"
            "🎯 <i>what's new today?</i> · <i>show me scholarships</i> · <i>any hackathons?</i>\n"
            "⏰ <i>what's due this week?</i> · <i>any deadlines this month?</i>\n"
            "⭐ <i>shortlist the first one</i> · <i>I'm interested in DAAD</i>\n"
            "✍️ <i>working on the Erasmus one</i> · 📨 <i>I applied to #12</i>\n"
            "🎉 <i>I got accepted into MLH</i> · 💙 <i>I was rejected from Chevening</i>\n"
            "📄 <i>my SOP is done</i> · <i>what documents do I need for DAAD?</i>\n"
            "📊 <i>how am I doing?</i> · 💸 <i>how much have I spent?</i>\n"
            "🏆 <i>I shipped the Alcademia beta</i> (logs a win)\n"
            "👀 <i>watch https://… Programme name</i>\n\n"
            "Or tap the menu below. Commands like /top still work too (/help_commands).")


# ------------------------------------------------------------------ web search (runs in the background)

def start_search(query: str) -> str:
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return "🔎 Web search needs your Claude API key. Add ANTHROPIC_API_KEY to the .env file and I'm ready."

    def run():
        from .bot import search, send_reply
        conn = connect()
        try:
            telegram.typing()
            send_reply(search(conn, query))
        except Exception as e:
            log.exception("search failed")
            telegram.send(f"😕 The search hit a problem: {esc(e)}")
        finally:
            conn.close()

    threading.Thread(target=run, name="search").start()
    return pick(f"🔎 On it. Searching the web for <b>{esc(query)}</b>. This takes a minute or two; "
                "I'll message you with what I find.",
                f"🔎 Looking for <b>{esc(query)}</b> across the web now. Give me a minute or two.")


# ------------------------------------------------------------------ intent rules

GREETING = re.compile(r"^(hi+|hey+|hello+|hola|yo|sup|what is up|wassup|howdy|good (morning|afternoon|evening|day)|"
                      r"morning|evening|gm|start)\b")
THANKS = re.compile(r"\b(thanks|thank you|thank u|ty|appreciate (it|you)|grateful|nice one)\b")
HOW_ARE_YOU = re.compile(r"\b(how are you|how is it going|how you doing|how do you do|you good)\b")
WHO = re.compile(r"\b(who are you|what are you|your name)\b")
BYE = re.compile(r"\b(bye|goodbye|good night|goodnight|gn|see you|later|talk later|ttyl)\b")
ACK = re.compile(r"^(ok|okay|k|kk|cool|nice|great|alright|got it|noted|lol|haha+|hmm+|wow|perfect|awesome|sweet)$")
MOOD_LOW = re.compile(r"\b(tired|exhausted|stressed|overwhelmed|burnt out|burned out|sad|demotivated|unmotivated|"
                      r"anxious|worried|discouraged|lazy|stuck|giving up|lost)\b")
MOOD_HIGH = re.compile(r"\b(i am (so )?(happy|excited|pumped|hyped|motivated)|let us go+|lets go+|lfg)\b")

APPLIED = re.compile(r"\b(?:i (?:have |just |finally |already )?(?:applied|submitted|sent)(?: (?:my )?application)?"
                     r"|applied|submitted)\s+(?:to|for|at)?\s*(?P<thing>.+)")
ACCEPTED = re.compile(r"\b(?:i (?:got|was|have been|been|am) (?:accepted|admitted|selected|shortlisted|in|chosen)"
                      r"|accepted (?:into|to|for|by)|i (?:won|got into|got in to|made it into))\s*(?:into|to|for|by|at)?"
                      r"\s+(?P<thing>.+)")
REJECTED = re.compile(r"\b(?:i (?:got|was|have been) (?:rejected|declined|turned down|not selected)"
                      r"|rejected (?:from|by)|i did not get(?: into)?|i did not make(?: it)?(?: into)?)"
                      r"\s*(?:from|by|for|into|in)?\s+(?P<thing>.+)")
PREPARING = re.compile(r"\b(?:i am |i will be )?(?:working on|preparing|drafting|starting on|started on|starting)"
                       r"(?: (?:my |the )?application (?:for|to))?\s+(?P<thing>.+)")
SHORTLIST = re.compile(r"\b(?:shortlist|bookmark|save|i am interested in|interested in|i want to apply (?:to|for)|"
                       r"i will apply (?:to|for)|i would like to apply (?:to|for)|let us do|go for)\s+(?P<thing>.+)")
SKIP = re.compile(r"\b(?:skip|not interested in|i am not interested in|ignore|remove|drop|hide)\s+(?P<thing>.+)")
WITHDRAW = re.compile(r"\b(?:withdraw(?:n)? (?:from|my application (?:from|to))?|i withdrew from)\s*(?P<thing>.+)")
DETAILS = re.compile(r"\b(?:tell me (?:more )?about|more (?:about|on|info on)|details (?:on|of|for|about)|"
                     r"show me|what about|info on|open)\s+(?P<thing>.+)")
DOCS_FOR = re.compile(r"\b(?:what|which) (?:documents|docs|papers|do i need|things do i need)"
                      r".*?\b(?:for|to apply (?:to|for))\s+(?P<thing>.+)")
SEARCH = re.compile(r"^(?:please )?(?:can you |could you )?(?:find|search(?: for| the web for)?|look (?:for|up)|"
                    r"google|hunt for|scout for|get me|any new)\s+(?:me\s+)?(?:some\s+)?(?P<q>.{3,})")
WATCH = re.compile(r"\bwatch\s+(?P<url>https?://\S+)\s*(?P<name>.*)")
DEADLINES = re.compile(r"\b(deadline|deadlines|due|closing|closes|close soon|expiring|running out|urgent|"
                       r"what is next|coming up)\b")
TODAY = re.compile(r"\b(today|anything new|what is new|new stuff|recommend|suggest|top picks?|best|"
                   r"what should i (apply|do|go for)|show (me )?(the )?picks|any good)\b")
MINE = re.compile(r"\b(my applications?|my (pipeline|shortlist|list)|what am i (applying|pursuing|working on)|"
                  r"what have i (applied|shortlisted)|where am i|status)\b")
PROGRESS = re.compile(r"\b(progress|how am i doing|how i am doing|stats|statistics|my numbers|report|summary|"
                      r"how far)\b")
COST = re.compile(r"\b(cost|costs|spent|spend|spending|bill|billing|how much money|credits left)\b")
HELP = re.compile(r"\b(help|what can you do|what do you do|how does this work|how do i use|commands|features|"
                  r"what can i (say|ask))\b")
DOCS = re.compile(r"\b(documents|docs|my papers|paperwork)\b")
WIN_WORDS = r"(won|published|passed|launched|got an award|got a scholarship|got the internship|got an offer|hit)"
LOG = re.compile(r"^(?:i |today i |just |finally )?(?:have |just |finally )?(?P<verb>shipped|finished|completed|built|"
                 r"deployed|launched|published|wrote|written|won|merged|presented|learned|learnt|passed|"
                 r"fixed|released|started|trained|submitted my paper|got an offer|got an award)\b(?P<rest>.*)")
NEGATIVE = re.compile(r"\b(not|no longer|have not|did not|still need|still working|isn't|not yet|unfinished|"
                      r"missing)\b")
POSITIVE = re.compile(r"\b(done|ready|finished|complete|completed|sorted|got|have|wrote|written|uploaded|"
                      r"submitted|received|signed|confirmed)\b")

MENU_BUTTONS = {
    "🎯 today": "today", "today": "today",
    "⏰ deadlines": "deadlines", "deadlines": "deadlines",
    "📋 my applications": "mine", "my applications": "mine",
    "🔎 search": "search_prompt", "search": "search_prompt",
    "📄 docs": "docs", "docs": "docs",
    "📊 progress": "progress", "progress": "progress",
}


def find_category(t: str) -> str | None:
    for cat, words in CATEGORY_WORDS.items():
        if any(re.search(rf"\b{re.escape(w)}\b", t) for w in words):
            return cat
    return None


def find_doc(t: str) -> str | None:
    pairs = sorted(((w, k) for k, ws in DOC_WORDS.items() for w in ws), key=lambda p: -len(p[0]))
    for w, k in pairs:
        if re.search(rf"\b{re.escape(w)}\b", t):
            return k
    return None


def deadline_window(t: str) -> tuple[int, str]:
    if re.search(r"\b(today|tonight)\b", t):
        return 0, "today"
    if re.search(r"\b(tomorrow)\b", t):
        return 1, "the next day"
    if re.search(r"\b(this|next) week\b|\bweek\b", t):
        return 7, "the next 7 days"
    if re.search(r"\b(this|next) month\b|\bmonth\b|\b30 days\b", t):
        return 30, "the next 30 days"
    return 14, "the next two weeks"


# ------------------------------------------------------------------ entry points

def respond(conn, raw: str) -> Reply:
    t = normalize(raw)
    if not t:
        return pick("👍", "🙂")

    # 1. menu buttons
    menu = MENU_BUTTONS.get(raw.strip().lower()) or MENU_BUTTONS.get(t)
    if menu == "today":
        return today_reply(conn)
    if menu == "deadlines":
        return deadlines_reply(conn)
    if menu == "mine":
        return mine_reply(conn)
    if menu == "docs":
        return docs_overview(conn)
    if menu == "progress":
        return progress_reply(conn)
    if menu == "search_prompt":
        set_pending(conn, "search_query", hours=1)
        return ("🔎 What should I look for? Describe it in your own words, e.g. "
                "<i>fully funded MSc in AI in Germany</i> or <i>AI hackathons with cash prizes</i>.")

    # 2. answers to something I just asked
    pending = get_pending(conn)
    if pending:
        kind = pending["kind"]
        if kind == "search_query" and not SEARCH.match(t):
            clear_pending(conn)
            return start_search(raw.strip())
        if kind == "followup" and (YES.match(t) or NO.match(t)):
            clear_pending(conn)
            return followup_answer(conn, pending["opp_id"], bool(YES.match(t)))
        if kind == "lesson":
            clear_pending(conn)
            if NO.match(t):
                return "No problem. Onwards. 🚀"
            row = get(conn, pending["opp_id"])
            journal(conn, "lesson", f"{row['title'] if row else 'Application'}: {raw.strip()}")
            return pick("📝 Saved to your lessons. That's how you get better each round. 💪",
                        "📝 Noted. You'll see this in your annual review, and it'll make the next one stronger.")
        if kind == "note":
            pass  # handled by the "save as note" button

    # 3. intents, most specific first
    if m := WATCH.search(raw):
        url, name = m.group("url"), m.group("name").strip() or m.group("url")
        conn.execute("INSERT OR IGNORE INTO watches(url,name) VALUES(?,?)", (url, name))
        conn.commit()
        return f"👀 Watching <b>{esc(name)}</b>. I'll tell you when that page changes in a way that matters."

    if m := DOCS_FOR.search(t):
        found = find_opps(conn, m.group("thing"))
        if len(found) == 1:
            return docs_for(conn, found[0])
        cat = find_category(m.group("thing"))
        if cat:
            labels = doc_config()["documents"]
            keys = doc_config()["requirements"].get(cat, [])
            return (f"📄 For {cat.replace('_', ' ')} applications you'll typically need:\n"
                    + "\n".join(f"{'✅' if doc_ready(conn, k) else '❌'} {esc(labels[k])}" for k in keys))

    doc = find_doc(t)
    if doc and not SEARCH.match(t) and (raw.strip().endswith("?") or re.match(r"(is|are|do|does|have|did) ", t)):
        label = doc_config()["documents"][doc]
        return (f"✅ Yes, <b>{esc(label)}</b> is marked ready." if doc_ready(conn, doc)
                else f"❌ Not yet. <b>{esc(label)}</b> isn't marked ready. Tell me when it is, e.g. <i>my {doc.replace('_', ' ')} is done</i>.")
    if doc and not SEARCH.match(t) and (POSITIVE.search(t) or NEGATIVE.search(t)):
        return doc_reply(conn, doc, ready=not NEGATIVE.search(t))

    for pattern, status, verb in ((REJECTED, "rejected", "get rejected from"),
                                  (ACCEPTED, "accepted", "get accepted into"),
                                  (WITHDRAW, "withdrawn", "withdraw from"),
                                  (APPLIED, "applied", "apply to"),
                                  (SKIP, "skipped", "want to skip"),
                                  (SHORTLIST, "shortlisted", "want to shortlist")):
        if m := pattern.search(t):
            thing = m.group("thing")
            if status == "applied" and re.match(r"(my paper|a paper|my assignment|my project)", thing):
                break  # "submitted my paper" is a log entry, not an application
            if status == "accepted" and re.match(r"^i won\b", t) and not find_opps(conn, thing):
                break  # "I won X" with X not tracked: a win for the log, handled below
            return status_from_text(conn, thing, status, verb)

    if m := LOG.match(t):
        is_win = bool(re.search(WIN_WORDS, t))
        journal(conn, "win" if is_win else "log", raw.strip())
        if is_win:
            return pick("🏆 That's a WIN, and it's logged! Proud of you.",
                        "🏆 Huge! Saved to your wins. This goes in the 2027 report.",
                        "🎉 Let's go! Logged as a win.")
        return pick("💪 Logged. Shipping beats planning, every time.", "📝 Saved to your growth ledger. Nice work.",
                    "✅ Noted. That's real progress.", "🔥 Logged. Keep stacking these.")

    if m := PREPARING.search(t):
        found = find_opps(conn, m.group("thing"))
        if len(found) == 1:
            return do_status(conn, found[0], "preparing")
        # "working on my research" etc. is progress, not an application
        journal(conn, "log", raw.strip())
        return pick("💪 Noted in your journal. Keep going!", "📝 Logged. Love the momentum.")

    if m := SEARCH.match(t):
        q = m.group("q")
        if cat := find_category(q):
            if re.fullmatch(rf"(new )?{'|'.join(map(re.escape, CATEGORY_WORDS[cat]))}", q.strip()):
                q = f"{q} for me"  # bare "find scholarships": let the profile shape it
        return start_search(q)

    if m := DETAILS.search(t):
        thing = m.group("thing")
        if cat := (find_category(thing) if not find_opps(conn, thing) else None):
            return category_reply(conn, cat)
        found = find_opps(conn, thing)
        if len(found) == 1:
            return as_cards(conn, found)
        if found:
            return as_cards(conn, found[:3], "I found a few that match. Here they are:")

    if DOCS.search(t):
        return docs_overview(conn)
    if DEADLINES.search(t):
        days, label = deadline_window(t)
        return deadlines_reply(conn, days, label)
    if MINE.search(t):
        return mine_reply(conn)
    if PROGRESS.search(t):
        return progress_reply(conn)
    if COST.search(t):
        return cost_reply(conn)
    if HELP.search(t):
        return help_reply()
    if (cat := find_category(t)) and re.search(r"\b(show|list|any|what|which|see|got|have|browse|open)\b|^\w+s?$", t):
        return category_reply(conn, cat)
    if TODAY.search(t):
        return today_reply(conn)

    # 4. small talk and mood
    if GREETING.match(t):
        return greeting(conn)
    if THANKS.search(t):
        return pick("Anytime! 🙌", "You got it. 💪", "Always. Go get them. 🚀", "My pleasure 🙂")
    if HOW_ARE_YOU.search(t):
        n = len(open_rows(conn))
        return pick(f"Running smoothly and watching {n} open opportunities for you. How about you?",
                    "All systems go 🛰️ How's your day going?")
    if WHO.search(t):
        return ("I'm your personal opportunity radar 🛰️ I search the web every morning for scholarships, "
                "internships, grants, hackathons and research programmes that fit you, track your applications, "
                "and keep your growth journal. Ask me <i>what can you do?</i>")
    if BYE.search(t):
        return pick(f"Good night, {first_name()} 🌙", "Talk soon 👋", "Later! I'll keep watching the radar. 🛰️")
    if MOOD_LOW.search(t):
        return mood_low(conn)
    if MOOD_HIGH.search(t):
        return pick("LET'S GO 🚀 Channel it: tap 🎯 Today and send one application while you're hyped.",
                    "Love that energy 🔥 Perfect moment to knock out something on your list.")
    if ACK.match(t):
        return pick("👍", "🙌", "Cool 🙂", "👌")

    # 5. weekly check-in answer
    opened = kv_get(conn, "checkin_open")
    if opened and datetime.fromisoformat(opened) > datetime.now(timezone.utc) - timedelta(days=3):
        kv_set(conn, "checkin_open", "")
        journal(conn, "checkin", raw.strip())
        return pick("📝 Check-in saved. Thanks for being honest with yourself. Have a strong week 💪",
                    "📝 Got it, saved to your journal. See you next Sunday. 🚀")

    # 6. didn't understand
    kv_set(conn, "ctx:last_text", raw.strip())
    return [(pick("Hmm, I didn't quite get that. 🤔", "I'm not sure what you mean there. 🤔",
                  "Sorry, that one went over my head. 🙈")
             + "\n\nYou can say things like <i>what's due this week</i>, <i>find AI internships</i>, "
               "<i>I applied to #12</i> or <i>my SOP is done</i>. Or tap <b>help</b>.",
             [[{"text": "📝 Save it as a note", "callback_data": "note:save"},
               {"text": "❓ Help", "callback_data": "help:show"}]])]


def greeting(conn) -> str:
    name = first_name()
    hello = pick(f"Good {part_of_day()}, {name}! ☀️" if part_of_day() == "morning" else f"Good {part_of_day()}, {name}!",
                 f"Hey {name} 👋", f"Hi {name}! 🙂")
    n_open = len(open_rows(conn))
    soon = [r for r in conn.execute("SELECT * FROM opportunities WHERE status IN ('shortlisted','preparing') "
                                    "AND deadline IS NOT NULL ORDER BY deadline").fetchall()
            if 0 <= (days_left(r) or -1) <= 7]
    lines = [hello]
    if soon:
        r = soon[0]
        lines.append(f"Heads up: <b>{esc(r['title'])}</b> closes in {days_left(r)} day{'s' if days_left(r) != 1 else ''}.")
    if n_open:
        lines.append(f"You have {n_open} open opportunit{'y' if n_open == 1 else 'ies'} on your radar.")
    lines.append(pick("What do you want to do?", "How can I help today?", "What's the plan?"))
    return "\n".join(lines)


def mood_low(conn) -> str:
    rows = conn.execute("SELECT * FROM opportunities WHERE status IN ('shortlisted','preparing') "
                        "ORDER BY deadline IS NULL, deadline").fetchall()
    small = ""
    if rows:
        r = rows[0]
        step = r["next_step"] or "open the page and read the requirements"
        small = f"\n\nIf you want one tiny step: <b>{esc(r['title'])}</b>: {esc(step)}. Just 20 minutes. That's it."
    return pick("That's real, and it's okay to feel that. 💙 Big goals are heavy; you don't have to carry them "
                "all at once.", "Hey, take a breath. 💙 You're building something serious, and some days are just hard.",
                "I hear you. 💙 Rest is part of the plan too, not a failure of it.") + small


def followup_answer(conn, opp_id: int, yes: bool) -> str:
    row = get(conn, opp_id)
    if not yes or not row:
        return pick("No problem 👍", "Okay, no reminder. 👌")
    due = (today() + timedelta(days=21)).isoformat()
    conn.execute("INSERT INTO followups(opp_id, due) VALUES(?,?)", (opp_id, due))
    conn.commit()
    return f"⏰ Done. I'll check in about <b>{esc(row['title'])}</b> on {due}."


def handle_callback(conn, data: str) -> Reply | None:
    """Buttons other than the card's status buttons."""
    kind, _, rest = data.partition(":")
    if kind == "doc":
        if rest in doc_config()["documents"]:
            return doc_reply(conn, rest, True)
    elif kind == "fu":
        answer, _, oid = rest.partition(":")
        clear_pending(conn)
        return followup_answer(conn, int(oid), answer == "yes") if oid.isdigit() else None
    elif kind == "pick":
        action, _, oid = rest.partition(":")
        row = get(conn, int(oid)) if oid.isdigit() else None
        if row and action in ("shortlisted", "preparing", "applied", "accepted", "rejected", "skipped", "withdrawn"):
            return do_status(conn, row, action)
    elif kind == "note":
        text = kv_get(conn, "ctx:last_text")
        if text:
            journal(conn, "log", text)
            kv_set(conn, "ctx:last_text", "")
            return "📝 Saved to your journal."
        return "Nothing to save."
    elif kind == "help":
        return help_reply()
    elif kind == "search":
        return start_search(f"{rest.replace('_', ' ')} opportunities for me")
    return None


def due_followups(conn):
    """Called by the scheduler: send follow-up nudges that are due."""
    for f in conn.execute("SELECT * FROM followups WHERE sent=0 AND due <= ?", (today().isoformat(),)).fetchall():
        row = get(conn, f["opp_id"])
        if row and row["status"] == "applied":
            telegram.send(f"📬 It's been 3 weeks since you applied to <b>{esc(row['title'])}</b>. "
                          "Heard anything? If not, a short polite follow-up email is totally normal.\n\n"
                          "Tell me how it went, e.g. <i>I got accepted into it</i> or <i>I was rejected from it</i>.")
            remember(conn, [row])
        conn.execute("UPDATE followups SET sent=1 WHERE id=?", (f["id"],))
    conn.commit()
