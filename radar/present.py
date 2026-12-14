"""How things look in Telegram: cards, buttons, calendar links, document readiness."""
from datetime import date, timedelta
from functools import lru_cache
from urllib.parse import urlencode

import yaml

from .db import ROOT, connect, days_left, kv_get, reasons
from .telegram import esc

CATEGORY_ICON = {
    "funding": "💰", "hackathon": "🏆", "credits": "☁️", "scholarship": "🎓", "research": "🔬",
    "internship": "💼", "fellowship": "🌍", "conference": "🎤", "learning": "📚", "open_source": "🧑‍💻",
    "publication": "📝", "visibility": "📣", "other": "✨",
}
MEDALS = ["🥇", "🥈", "🥉"]


# ------------------------------------------------------------------ documents

@lru_cache
def doc_config() -> dict:
    return yaml.safe_load((ROOT / "config" / "documents.yaml").read_text(encoding="utf-8"))


def doc_ready(conn, key: str) -> bool:
    return kv_get(conn, f"doc:{key}") == "ready"


def missing_docs(category: str | None, conn=None) -> list[str]:
    cfg = doc_config()
    keys = cfg["requirements"].get(category or "other", [])
    own = conn is None
    conn = conn or connect()
    try:
        return [cfg["documents"][k] for k in keys if k in cfg["documents"] and not doc_ready(conn, k)]
    finally:
        if own:
            conn.close()


# ------------------------------------------------------------------ pieces

def score_bar(score: int | None, width: int = 20) -> str:
    s = max(0, min(100, score or 0))
    filled = round(s / 100 * width)
    return "█" * filled + "░" * (width - filled) + f"  {s}/100"


def deadline_label(row) -> str:
    d = days_left(row)
    if d is None:
        return "No fixed deadline"
    when = date.fromisoformat(row["deadline"]).strftime("%a %d %b %Y")
    if d < 0:
        return f"Closed ({when})"
    if d == 0:
        return f"⏰ Closes TODAY ({when})"
    if d == 1:
        return f"⏰ Closes TOMORROW ({when})"
    return f"⏰ {d} days left ({when})" if d <= 14 else f"🗓 {d} days left ({when})"


def calendar_link(row) -> str | None:
    if not row["deadline"]:
        return None
    d = date.fromisoformat(row["deadline"])
    return "https://calendar.google.com/calendar/render?" + urlencode({
        "action": "TEMPLATE",
        "text": f"DEADLINE: {row['title']}",
        "dates": f"{d:%Y%m%d}/{d + timedelta(days=1):%Y%m%d}",
        "details": f"{row['next_step'] or ''}\n\n{row['url']}",
    })


# ------------------------------------------------------------------ cards

def card(row, rank: int | None = None, conn=None) -> str:
    icon = CATEGORY_ICON.get(row["category"] or "other", "✨")
    prefix = MEDALS[rank] + " " if rank is not None and rank < 3 else ""
    lines = [
        f"{prefix}<b>{esc(row['title'])}</b>",
        f"{icon} {esc(row['organization'])} · {esc((row['category'] or '').replace('_', ' ').title())}"
        + (f" · {esc(row['location'])}" if row["location"] else ""),
        f"<code>{score_bar(row['score'])}</code>",
        deadline_label(row),
    ]
    if row["value"]:
        lines.append(f"💵 {esc(row['value'])}")
    lines.append("")
    elig_icon = {"eligible": "✅", "likely": "🟢", "unclear": "❔"}.get(row["eligibility"], "⚠️")
    lines.append(f"{elig_icon} {esc(row['eligibility_note'])}")
    lines += [f"✅ {esc(w)}" for w in reasons(row)]
    lines.append("")
    missing = missing_docs(row["category"], conn)
    lines.append(f"📄 You still need: {esc(' · '.join(missing))}" if missing else "📄 Your documents are ready ✅")
    if row["next_step"]:
        lines.append(f"➜ {esc(row['next_step'])}")
    lines.append(f"<i>#{row['id']} · {esc(row['status'])}</i>")
    return "\n".join(lines)


def card_buttons(row) -> list[list[dict]]:
    oid = row["id"]
    status = row["status"]
    if status in ("shortlisted", "preparing", "applied"):
        first = [{"text": "✍️ Preparing", "callback_data": f"prep:{oid}"},
                 {"text": "📨 Applied", "callback_data": f"applied:{oid}"}]
    else:
        first = [{"text": "⭐ Shortlist", "callback_data": f"short:{oid}"},
                 {"text": "✖ Skip", "callback_data": f"skip:{oid}"}]
    if str(row["url"]).startswith(("http://", "https://")):  # Telegram rejects the whole message otherwise
        first.append({"text": "🔗 Open", "url": row["url"]})
    second = [{"text": "👍", "callback_data": f"good:{oid}"}, {"text": "👎", "callback_data": f"bad:{oid}"}]
    cal = calendar_link(row)
    if cal:
        second.append({"text": "📅 Add to calendar", "url": cal})
    return [first, second]


def one_liner(row) -> str:
    icon = CATEGORY_ICON.get(row["category"] or "other", "✨")
    d = days_left(row)
    when = "no deadline" if d is None else f"{d} days"
    return f"{icon} #{row['id']} {esc(row['title'])} · {row['score']} · {when}"


def progress_bar(done: int, goal: int, width: int = 10) -> str:
    filled = min(width, round(done / goal * width)) if goal else 0
    return "█" * filled + "░" * (width - filled) + f"  {done} / {goal}"
