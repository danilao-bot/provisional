"""Daily discovery run, alerts, digest, reminders and the weekly report."""
import json
import logging
import os
from datetime import date

import yaml

from . import llm, sources, telegram
from .db import (ACTIVE, ROOT, add_candidate, connect, days_left, expire_past_deadlines, kv_get, kv_set, now, reasons,
                 set_status, today)
from .telegram import esc

log = logging.getLogger("radar")
MAX_EVALS = int(os.environ.get("RADAR_MAX_EVALS", "40"))
ALERT_DAYS = 21          # P1 alert: high-tier match closing within this many days
REMINDER_DAYS = (1, 3, 7, 14, 30)


def load_sources() -> dict:
    return yaml.safe_load((ROOT / "config" / "sources.yaml").read_text(encoding="utf-8"))


# ------------------------------------------------------------------ collect

def collect(conn) -> int:
    cfg = load_sources()
    cands = []
    for s in cfg.get("rss", []):
        got = sources.fetch_rss(s["name"], s["url"], s.get("pages", 1))
        log.info("%s: %d entries", s["name"], len(got))
        cands += got
    if cfg.get("devpost", {}).get("enabled"):
        got = sources.fetch_devpost(cfg["devpost"].get("pages", 1))
        log.info("Devpost: %d entries", len(got))
        cands += got
    added = 0
    for c in cands:
        if add_candidate(conn, c.url, c.title, c.source, c.published, c.summary):
            added += 1
    log.info("new candidates: %d", added)
    return added


def search_web(conn) -> int:
    """Live web search, one Claude search session per theme in sources.yaml."""
    cfg = load_sources().get("search") or {}
    if not cfg.get("enabled"):
        return 0
    added = 0
    for theme in cfg.get("themes", []):
        try:
            found = llm.web_search(theme, cfg.get("max_searches_per_theme", 5))
        except Exception as e:
            log.error("web search failed for theme '%s': %s", theme[:50], e)
            continue
        for f in found:
            if add_candidate(conn, f["url"], f["title"], "Web search", None, f.get("summary", "")):
                added += 1
    log.info("web search added %d new candidates", added)
    return added


def seed_watches(conn):
    for w in load_sources().get("seed_watches", []) or []:
        conn.execute("INSERT OR IGNORE INTO watches(url,name) VALUES(?,?)", (w["url"], w["name"]))
    conn.commit()


# ------------------------------------------------------------------ triage + evaluate

def triage_new(conn) -> int:
    rows = conn.execute("SELECT id,title,summary,source FROM opportunities WHERE status='new'").fetchall()
    if not rows:
        return 0
    verdicts = llm.triage([dict(r) for r in rows])
    kept = 0
    for r in rows:
        v = verdicts.get(r["id"])
        if v is None:
            continue  # model skipped it; retry next run
        if v.keep:
            conn.execute("UPDATE opportunities SET status='triaged' WHERE id=?", (r["id"],))
            kept += 1
        else:
            conn.execute("UPDATE opportunities SET status='dropped', drop_reason=? WHERE id=?",
                         (f"triage: {v.reason}", r["id"]))
    conn.commit()
    log.info("triage kept %d of %d", kept, len(rows))
    return kept


def evaluate_triaged(conn, ids: list[int] | None = None) -> int:
    if ids:
        rows = conn.execute(f"SELECT * FROM opportunities WHERE status='triaged' AND id IN "
                            f"({','.join('?' * len(ids))})", ids).fetchall()
    else:
        rows = conn.execute("SELECT * FROM opportunities WHERE status='triaged' ORDER BY id LIMIT ?",
                            (MAX_EVALS,)).fetchall()
    feedback = [dict(r) for r in conn.execute(
        "SELECT title, category, feedback FROM opportunities WHERE feedback IS NOT NULL "
        "ORDER BY status_changed_at DESC LIMIT 15").fetchall()]
    done = 0
    for r in rows:
        try:
            text = sources.page_text(r["url"]) if r["source"] != "Devpost" else ""
        except Exception as e:
            log.warning("page fetch failed for %s: %s", r["url"], e)
            text = ""
        text = f"{r['summary'] or ''}\n\n{text}".strip()
        try:
            ev = llm.evaluate(r["title"], r["url"], r["source"], text, feedback)
        except Exception as e:
            log.error("evaluation failed for #%d: %s", r["id"], e)
            continue
        if ev is None:
            conn.execute("UPDATE opportunities SET status='dropped', drop_reason='model declined' WHERE id=?",
                         (r["id"],))
            continue
        status, drop = "evaluated", None
        if not ev.is_opportunity:
            status, drop = "dropped", "not an opportunity"
        elif ev.eligibility == "ineligible":
            status, drop = "dropped", f"ineligible: {ev.eligibility_note}"
        deadline = ev.deadline
        try:
            if deadline and date.fromisoformat(deadline) < today():
                status, drop = "expired", "deadline passed"
        except ValueError:
            deadline = None
        conn.execute(
            """UPDATE opportunities SET status=?, drop_reason=?, title=?, organization=?, category=?,
               deadline=?, location=?, eligibility=?, eligibility_note=?, value=?, score=?, tier=?,
               why=?, next_step=?, evaluated_at=?, status_changed_at=? WHERE id=?""",
            (status, drop, ev.title or r["title"], ev.organization, ev.category, deadline, ev.location,
             ev.eligibility, ev.eligibility_note, ev.value, max(0, min(100, ev.score)), ev.tier,
             json.dumps(ev.why), ev.next_step, now(), now(), r["id"]))
        conn.commit()
        done += 1
    log.info("evaluated %d", done)
    return done


# ------------------------------------------------------------------ formatting

def deadline_label(row) -> str:
    d = days_left(row)
    if d is None:
        return "no fixed deadline"
    when = date.fromisoformat(row["deadline"]).strftime("%d %b %Y")
    if d == 0:
        return f"⏰ closes TODAY ({when})"
    return f"⏰ {d} days left ({when})" if d <= 14 else f"closes {when} ({d} days)"


def card(row, full: bool = True) -> str:
    head = (f"<b>{esc(row['title'])}</b>\n{esc(row['organization'])} · {esc(row['category'])} · "
            f"fit {row['score']}/100\n{deadline_label(row)}")
    if not full:
        return head
    why = "\n".join(f"• {esc(w)}" for w in reasons(row))
    elig = f"Eligibility: {esc(row['eligibility'])} - {esc(row['eligibility_note'])}"
    return (f"{head}\n💰 {esc(row['value'])}\n{why}\n{elig}\n➜ {esc(row['next_step'])}\n"
            f"<a href=\"{esc(row['url'])}\">Open</a> · /short {row['id']} · /skip {row['id']} · "
            f"/good {row['id']} · /bad {row['id']}")


def pick_top(rows, n=3):
    """Best n, but spread across categories so the top 3 aren't three near-identical things."""
    ranked = sorted(rows, key=lambda r: ({"high": 0, "medium": 1, "low": 2}[r["tier"]], -r["score"]))
    top, seen = [], set()
    for r in ranked:
        if r["category"] not in seen:
            top.append(r)
            seen.add(r["category"])
        if len(top) == n:
            return top
    for r in ranked:
        if r["id"] not in {t["id"] for t in top}:
            top.append(r)
        if len(top) == n:
            break
    return top


# ------------------------------------------------------------------ outputs

def send_alerts(conn):
    rows = conn.execute("SELECT * FROM opportunities WHERE status='evaluated' AND tier='high' AND alerted=0"
                        ).fetchall()
    for r in rows:
        d = days_left(r)
        if d is not None and d <= ALERT_DAYS:
            telegram.send(f"🚨 <b>URGENT MATCH</b>, closes soon\n\n{card(r)}")
            conn.execute("UPDATE opportunities SET alerted=1 WHERE id=?", (r["id"],))
    conn.commit()


def send_digest(conn, scanned: int):
    rows = conn.execute("SELECT * FROM opportunities WHERE status='evaluated' AND digested=0 "
                        "AND tier IN ('high','medium')").fetchall()
    msg = [f"🎯 <b>Opportunity radar</b>, {today().strftime('%a %d %b')}"]
    if rows:
        top = pick_top(rows)
        msg.append("<b>Top picks</b>")
        msg += [f"{i}. {card(r)}" for i, r in enumerate(top, 1)]
        top_ids = {t["id"] for t in top}
        rest = sorted((r for r in rows if r["id"] not in top_ids), key=lambda r: -r["score"])
        if rest:
            msg.append("<b>Also worth a look</b>\n" + "\n".join(
                f"#{r['id']} {esc(r['title'])} · {r['score']} · {deadline_label(r)}" for r in rest[:12])
                + ("\n…more with /list" if len(rest) > 12 else "") + "\nDetails: /info &lt;id&gt;")
    else:
        msg.append("Nothing new worth your time today.")
    due = upcoming(conn, 14)
    if due:
        msg.append("<b>Your deadlines (14 days)</b>\n" + "\n".join(
            f"#{r['id']} {esc(r['title'])} [{r['status']}] · {deadline_label(r)}" for r in due))
    msg.append(f"<i>{scanned} new items scanned · {len(rows)} recommended</i>")
    telegram.send("\n\n".join(msg))
    conn.execute("UPDATE opportunities SET digested=1 WHERE status='evaluated' AND digested=0")
    conn.commit()


def upcoming(conn, days: int):
    rows = conn.execute(f"SELECT * FROM opportunities WHERE status IN ({','.join('?' * len(ACTIVE))}) "
                        "AND deadline IS NOT NULL ORDER BY deadline", ACTIVE).fetchall()
    return [r for r in rows if r["status"] != "applied" and (days_left(r) or 0) <= days]


def send_reminders(conn):
    for r in conn.execute("SELECT * FROM opportunities WHERE status IN ('shortlisted','preparing') "
                          "AND deadline IS NOT NULL").fetchall():
        d = days_left(r)
        if d is None or d < 0:
            continue
        t = min((x for x in REMINDER_DAYS if x >= d), default=None)
        if t is None or conn.execute("SELECT 1 FROM reminders_sent WHERE opp_id=? AND days_before=?",
                                     (r["id"], t)).fetchone():
            continue
        telegram.send(f"⏳ <b>Reminder</b>: {deadline_label(r)}\n<b>{esc(r['title'])}</b> [{r['status']}]\n"
                      f"➜ {esc(r['next_step'])}\n<a href=\"{esc(r['url'])}\">Open</a> · "
                      f"/prep {r['id']} · /applied {r['id']}")
        conn.execute("INSERT INTO reminders_sent VALUES(?,?)", (r["id"], t))
    conn.commit()


def check_watches(conn):
    for w in conn.execute("SELECT * FROM watches").fetchall():
        try:
            h, text = sources.content_hash(w["url"])
        except Exception as e:
            log.warning("watch %s failed: %s", w["name"], e)
            continue
        if w["content_hash"] and h != w["content_hash"]:
            change = llm.watch_change(w["name"], w["last_text"] or "", text)
            if change and change.meaningful:
                icon = "🟢" if change.applications_open == "yes" else "👀"
                telegram.send(f"{icon} <b>Watchlist: {esc(w['name'])}</b> changed\n{esc(change.summary)}\n"
                              f"Applications open: {change.applications_open}\n"
                              f"<a href=\"{esc(w['url'])}\">Open page</a>")
                conn.execute("UPDATE watches SET last_changed=? WHERE id=?", (now(), w["id"]))
        conn.execute("UPDATE watches SET content_hash=?, last_text=?, last_checked=? WHERE id=?",
                     (h, text, now(), w["id"]))
        conn.commit()


def weekly_report(conn):
    def count(sql, *args):
        return conn.execute(sql, args).fetchone()[0]
    week = "date('now','-7 days')"
    found = count(f"SELECT COUNT(*) FROM opportunities WHERE found_at >= {week}")
    recommended = count(f"SELECT COUNT(*) FROM opportunities WHERE evaluated_at >= {week} AND tier IN ('high','medium') AND status != 'dropped'")
    moved = {s: count(f"SELECT COUNT(*) FROM opportunities WHERE status=? AND status_changed_at >= {week}", s)
             for s in ("shortlisted", "preparing", "applied", "accepted", "rejected")}
    pending = conn.execute("SELECT * FROM opportunities WHERE status='applied' ORDER BY status_changed_at").fetchall()
    expired = conn.execute(f"SELECT title FROM opportunities WHERE status='expired' AND status_changed_at >= {week} "
                           "AND id IN (SELECT opp_id FROM reminders_sent)").fetchall()
    logs = conn.execute(f"SELECT text FROM journal WHERE created_at >= {week} ORDER BY id").fetchall()
    lines = [f"📊 <b>Weekly report</b>, week of {today().strftime('%d %b %Y')}",
             f"Found {found} · recommended {recommended}\n"
             f"Shortlisted {moved['shortlisted']} · preparing {moved['preparing']} · applied {moved['applied']}\n"
             f"Accepted {moved['accepted']} · rejected {moved['rejected']}"]
    if pending:
        lines.append("<b>Awaiting response</b>\n" + "\n".join(f"#{r['id']} {esc(r['title'])}" for r in pending))
    if expired:
        lines.append("<b>Missed (shortlisted but expired)</b>\n" + "\n".join(f"• {esc(r['title'])}" for r in expired))
    if logs:
        lines.append("<b>Your log this week</b>\n" + "\n".join(f"• {esc(r['text'])}" for r in logs))
    due = upcoming(conn, 30)
    if due:
        lines.append("<b>Next 30 days</b>\n" + "\n".join(f"#{r['id']} {esc(r['title'])} · {deadline_label(r)}" for r in due))
    lines.append("📝 <b>Weekly check-in</b>, reply in one message:\n"
                 "1. What did you ship or finish?\n2. What did you apply to?\n"
                 "3. What are you working on?\n4. Next milestone?")
    telegram.send("\n\n".join(lines))
    kv_set(conn, "checkin_open", now())


# ------------------------------------------------------------------ entry points

def daily():
    conn = connect()
    seed_watches(conn)
    expire_past_deadlines(conn)
    scanned = collect(conn) + search_web(conn)
    triage_new(conn)
    evaluate_triaged(conn)
    send_alerts(conn)
    send_digest(conn, scanned)
    send_reminders(conn)
    check_watches(conn)
    kv_set(conn, "last_run", now())
