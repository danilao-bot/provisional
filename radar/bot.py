"""Telegram commands. Processed each time `python -m radar bot` runs (hourly in GitHub Actions)."""
import logging
from datetime import datetime, timedelta, timezone

from . import llm, telegram
from .db import ACTIVE, add_candidate, connect, get, kv_get, kv_set, now, normalize_url, set_status
from .pipeline import card, deadline_label, evaluate_triaged, pick_top, upcoming
from .telegram import esc

log = logging.getLogger("radar")

HELP = """<b>Opportunity radar commands</b>
/search AI research internships Europe: live web search, evaluated for you
/top: best 3 open recommendations
/list: all open recommendations
/info 12: full card for #12
/short 12: shortlist (turns on deadline reminders)
/prep 12: mark as preparing
/applied 12: mark as submitted
/result 12 accepted|rejected|withdrawn
/skip 12: not interested
/good 12 · /bad 12: teach the ranking your taste
/mine: everything you're pursuing
/deadlines: your deadlines, next 30 days
/watch URL Name: watch a page for a new round
/watches: list watched pages
/log text: add to your growth ledger
/win text: record an achievement
Any other message is saved to your journal."""

STATUS_CMDS = {"/short": "shortlisted", "/prep": "preparing", "/applied": "applied", "/skip": "skipped"}


def _id(arg: str) -> int | None:
    arg = arg.strip().lstrip("#")
    return int(arg) if arg.isdigit() else None


def handle(conn, text: str) -> str:
    cmd, _, arg = text.strip().partition(" ")
    cmd = cmd.split("@")[0].lower()

    if cmd in ("/start", "/help"):
        return HELP
    if cmd == "/search":
        return search(conn, arg.strip())
    if cmd == "/top":
        rows = conn.execute("SELECT * FROM opportunities WHERE status='evaluated' AND tier IN ('high','medium')"
                            ).fetchall()
        return "\n\n".join(f"{i}. {card(r)}" for i, r in enumerate(pick_top(rows), 1)) or "Nothing open right now."
    if cmd == "/list":
        rows = conn.execute("SELECT * FROM opportunities WHERE status='evaluated' AND tier IN ('high','medium') "
                            "ORDER BY score DESC LIMIT 40").fetchall()
        return "\n".join(f"#{r['id']} {esc(r['title'])} · {r['score']} · {deadline_label(r)}" for r in rows) \
            or "Nothing open right now."
    if cmd == "/info":
        r = get(conn, _id(arg) or -1)
        return card(r) + f"\nStatus: {r['status']}" if r and r["score"] is not None else "No evaluated item with that id."
    if cmd in STATUS_CMDS or cmd == "/result":
        parts = arg.split()
        oid = _id(parts[0]) if parts else None
        r = get(conn, oid or -1)
        if not r:
            return "Usage: /short 12 (use the # number from the digest)"
        status = STATUS_CMDS.get(cmd)
        if cmd == "/result":
            status = parts[1].lower() if len(parts) > 1 else ""
            if status not in ("accepted", "rejected", "withdrawn"):
                return "Usage: /result 12 accepted|rejected|withdrawn"
        set_status(conn, r["id"], status)
        extra = ""
        if status == "shortlisted":
            extra = f"\n{deadline_label(r)}. I'll remind you at 30/14/7/3/1 days.\n➜ {esc(r['next_step'])}"
        if status == "accepted":
            conn.execute("INSERT INTO journal(created_at,kind,text) VALUES(?,?,?)",
                         (now(), "win", f"Accepted: {r['title']}"))
            conn.commit()
            extra = "\n🎉 Congratulations! Logged as a win."
        return f"#{r['id']} {esc(r['title'])} → <b>{status}</b>{extra}"
    if cmd in ("/good", "/bad"):
        r = get(conn, _id(arg) or -1)
        if not r:
            return "Usage: /good 12"
        conn.execute("UPDATE opportunities SET feedback=?, status_changed_at=? WHERE id=?",
                     (cmd[1:], now(), r["id"]))
        conn.commit()
        return f"Noted. Future rankings will learn from #{r['id']}."
    if cmd == "/mine":
        rows = conn.execute(f"SELECT * FROM opportunities WHERE status IN ({','.join('?' * len(ACTIVE))}) "
                            "ORDER BY status, deadline", ACTIVE).fetchall()
        return "\n".join(f"#{r['id']} [{r['status']}] {esc(r['title'])} · {deadline_label(r)}" for r in rows) \
            or "You're not pursuing anything yet. /top to pick something."
    if cmd == "/deadlines":
        rows = upcoming(conn, 30)
        return "\n".join(f"#{r['id']} {esc(r['title'])} [{r['status']}] · {deadline_label(r)}" for r in rows) \
            or "No shortlisted deadlines in the next 30 days."
    if cmd == "/watch":
        url, _, name = arg.strip().partition(" ")
        if not url.startswith("http"):
            return "Usage: /watch https://example.org/programme Programme name"
        conn.execute("INSERT OR IGNORE INTO watches(url,name) VALUES(?,?)", (url, name.strip() or url))
        conn.commit()
        return f"Watching {esc(name or url)}. I'll tell you when the page changes in a way that matters."
    if cmd == "/watches":
        rows = conn.execute("SELECT * FROM watches ORDER BY name").fetchall()
        return "\n".join(f"• {esc(w['name'])} (last change: {(w['last_changed'] or 'none')[:10]})" for w in rows) \
            or "No watched pages."
    if cmd in ("/log", "/win"):
        if not arg.strip():
            return f"Usage: {cmd} what you did"
        conn.execute("INSERT INTO journal(created_at,kind,text) VALUES(?,?,?)", (now(), cmd[1:], arg.strip()))
        conn.commit()
        return "Logged ✅" if cmd == "/log" else "Win recorded 🏆"
    if cmd.startswith("/"):
        return "Unknown command. /help"

    # Free text: weekly check-in answer if one is open, else a journal note.
    opened = kv_get(conn, "checkin_open")
    kind = "log"
    if opened and datetime.fromisoformat(opened) > datetime.now(timezone.utc) - timedelta(days=3):
        kind = "checkin"
        kv_set(conn, "checkin_open", "")
    conn.execute("INSERT INTO journal(created_at,kind,text) VALUES(?,?,?)", (now(), kind, text.strip()))
    conn.commit()
    return "Check-in saved. Have a strong week 💪" if kind == "checkin" else "Saved to your journal ✅"


def search(conn, query: str) -> str:
    if len(query) < 4:
        return "Usage: /search what you're looking for, e.g. /search fully funded MSc AI Germany 2027"
    found = llm.web_search(query, 6)
    ids, known = [], []
    for f in found:
        oid = add_candidate(conn, f["url"], f["title"], "Web search", None, f.get("summary", ""))
        if oid:
            ids.append(oid)
        else:
            row = conn.execute("SELECT * FROM opportunities WHERE url=?", (normalize_url(f["url"]),)).fetchone()
            if row and row["score"] is not None:
                known.append(row)
    if ids:  # user asked explicitly, so skip triage and evaluate everything found
        conn.execute(f"UPDATE opportunities SET status='triaged' WHERE id IN ({','.join('?' * len(ids))})", ids)
        conn.commit()
        evaluate_triaged(conn, ids)
    rows = [get(conn, i) for i in ids] + known
    good = sorted((r for r in rows if r["status"] in ("evaluated",) + ACTIVE), key=lambda r: -(r["score"] or 0))
    if not good:
        return f"🔎 Searched for <i>{esc(query)}</i>: found {len(found)} results, none that fit you and are still open."
    head = f"🔎 <b>{esc(query)}</b>: {len(good)} worth a look (of {len(found)} found)"
    return "\n\n".join([head] + [card(r) for r in good[:6]])


def process():
    conn = connect()
    offset = int(kv_get(conn, "tg_offset", "0"))
    me = str(telegram.chat_id())
    for upd in telegram.updates(offset):
        offset = upd["update_id"] + 1
        kv_set(conn, "tg_offset", offset)  # persist first so a crash never replays a command
        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != me or not msg.get("text"):
            continue  # only you can control your radar
        try:
            reply = handle(conn, msg["text"])
        except Exception as e:
            log.exception("command failed")
            reply = f"Something went wrong: {esc(e)}"
        telegram.send(reply)
