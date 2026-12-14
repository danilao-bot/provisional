"""Daily discovery run, alerts, digest, reminders and the weekly report."""
import json
import logging
import os
from datetime import date, timedelta

import yaml

from . import llm, sources, telegram
from .db import (ACTIVE, ROOT, add_candidate, connect, days_left, expire_past_deadlines, kv_get, kv_set, now, spend,
                 today)
from .present import (card, card_buttons, deadline_label, doc_config, doc_ready, missing_docs, one_liner,
                      progress_bar)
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


# ------------------------------------------------------------------ outputs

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


def send_card(conn, row, header: str = "", rank: int | None = None):
    text = (header + "\n\n" if header else "") + card(row, rank, conn)
    telegram.send(text, card_buttons(row))


def upcoming(conn, days: int):
    rows = conn.execute(f"SELECT * FROM opportunities WHERE status IN ({','.join('?' * len(ACTIVE))}) "
                        "AND deadline IS NOT NULL ORDER BY deadline", ACTIVE).fetchall()
    return [r for r in rows if r["status"] != "applied" and (days_left(r) or 0) <= days]


def send_alerts(conn):
    rows = conn.execute("SELECT * FROM opportunities WHERE status='evaluated' AND tier='high' AND alerted=0"
                        ).fetchall()
    for r in rows:
        d = days_left(r)
        if d is not None and d <= ALERT_DAYS:
            send_card(conn, r, "🚨 <b>URGENT: strong match, closing soon</b>")
            conn.execute("UPDATE opportunities SET alerted=1, digested=1 WHERE id=?", (r["id"],))
    conn.commit()


def send_digest(conn, scanned: int):
    rows = conn.execute("SELECT * FROM opportunities WHERE status='evaluated' AND digested=0 "
                        "AND tier IN ('high','medium')").fetchall()
    top = pick_top(rows) if rows else []
    top_ids = {t["id"] for t in top}
    rest = sorted((r for r in rows if r["id"] not in top_ids), key=lambda r: -r["score"])
    due = upcoming(conn, 7)

    # 1. Header: the whole day at a glance
    head = [f"🎯 <b>Radar</b> · {today().strftime('%a %d %b')}",
            f"{len(top)} top picks · {len(rest)} others · {len(due)} of your deadlines this week"
            if rows or due else "Nothing new worth your time today. Your search is still running daily."]
    for r in due[:3]:
        missing = missing_docs(r["category"], conn)
        head.append(f"⏰ {esc(r['title'])}: {deadline_label(r)}"
                    + (f", still need {esc(missing[0])}" if missing else ""))
    telegram.send("\n".join(head))

    # 2. One message per top pick, each with its own buttons
    for i, r in enumerate(top):
        send_card(conn, r, rank=i)

    # 3. Everything else, compact
    if rest:
        more = "\n".join(one_liner(r) for r in rest[:15])
        extra = f"\n…and {len(rest) - 15} more: /list" if len(rest) > 15 else ""
        telegram.send(f"📋 <b>Also today</b>\n{more}{extra}\n\nTap /info and the number for the full card.")

    spent, searches = spend(conn, "date('now','-1 day')")
    telegram.send(f"<i>{scanned} new items scanned · {searches} web searches · ${spent:.2f} today</i>")
    conn.execute("UPDATE opportunities SET digested=1 WHERE status='evaluated' AND digested=0")
    conn.commit()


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
        send_card(conn, r, f"⏳ <b>Reminder</b>: {deadline_label(r)}")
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
                telegram.send(f"{icon} <b>Watchlist: {esc(w['name'])}</b>\n{esc(change.summary)}\n"
                              f"Applications open: <b>{change.applications_open}</b>",
                              [[{"text": "🔗 Open page", "url": w["url"]}]])
                conn.execute("UPDATE watches SET last_changed=? WHERE id=?", (now(), w["id"]))
        conn.execute("UPDATE watches SET content_hash=?, last_text=?, last_checked=? WHERE id=?",
                     (h, text, now(), w["id"]))
        conn.commit()


def monthly_goal() -> int:
    prof = yaml.safe_load((ROOT / "config" / "profile.yaml").read_text(encoding="utf-8"))
    return int(prof.get("monthly_application_goal") or 4)


def checkin_streak(conn) -> int:
    """Consecutive weeks (counting back from this one) with at least one check-in."""
    weeks = {r[0] for r in conn.execute("SELECT strftime('%Y-%W', created_at) FROM journal WHERE kind='checkin'")}
    streak, d = 0, today()
    if d.strftime("%Y-%W") not in weeks:   # this week's check-in may not be in yet
        d -= timedelta(days=7)
    while d.strftime("%Y-%W") in weeks:
        streak += 1
        d -= timedelta(days=7)
    return streak


def weekly_report(conn):
    def count(sql, *args):
        return conn.execute(sql, args).fetchone()[0]
    week = "date('now','-7 days')"
    month = "date('now','start of month')"
    found = count(f"SELECT COUNT(*) FROM opportunities WHERE found_at >= {week}")
    recommended = count(f"SELECT COUNT(*) FROM opportunities WHERE evaluated_at >= {week} "
                        "AND tier IN ('high','medium') AND status != 'dropped'")
    applied_month = count(f"SELECT COUNT(*) FROM opportunities WHERE status IN "
                          f"('applied','accepted','rejected') AND status_changed_at >= {month}")
    pipeline = {s: count("SELECT COUNT(*) FROM opportunities WHERE status=?", s)
                for s in ("shortlisted", "preparing", "applied")}
    outcomes = {s: count(f"SELECT COUNT(*) FROM opportunities WHERE status=? AND status_changed_at >= {week}", s)
                for s in ("accepted", "rejected")}
    pending = conn.execute("SELECT * FROM opportunities WHERE status='applied' ORDER BY status_changed_at").fetchall()
    missed = conn.execute(f"SELECT title FROM opportunities WHERE status='expired' AND status_changed_at >= {week} "
                          "AND id IN (SELECT opp_id FROM reminders_sent)").fetchall()
    logs = conn.execute(f"SELECT kind, text FROM journal WHERE created_at >= {week} ORDER BY id").fetchall()
    week_cost, week_searches = spend(conn, week)
    month_cost, _ = spend(conn, month)
    streak = checkin_streak(conn)

    lines = [f"📊 <b>Week {today().strftime('%W · %Y')}</b>",
             f"<code>Applications this month  {progress_bar(applied_month, monthly_goal())}</code>\n"
             f"Check-in streak  {'🔥 ' if streak else ''}{streak} week{'s' if streak != 1 else ''}\n"
             f"Pipeline  ⭐ {pipeline['shortlisted']} shortlisted → ✍️ {pipeline['preparing']} preparing → "
             f"📨 {pipeline['applied']} applied\n"
             f"This week  🔎 {found} found · 🎯 {recommended} recommended"
             + (f" · 🎉 {outcomes['accepted']} accepted" if outcomes["accepted"] else "")
             + (f" · {outcomes['rejected']} rejected" if outcomes["rejected"] else "")]
    if pending:
        lines.append("<b>Awaiting response</b>\n" + "\n".join(f"📨 #{r['id']} {esc(r['title'])}" for r in pending))
    if missed:
        lines.append("<b>Missed</b> (shortlisted, then expired)\n" + "\n".join(f"• {esc(r['title'])}" for r in missed))
    if logs:
        lines.append("<b>Your week</b>\n" + "\n".join(
            f"{'🏆' if r['kind'] == 'win' else '•'} {esc(r['text'])}" for r in logs))
    due = upcoming(conn, 30)
    if due:
        lines.append("<b>Next 30 days</b>\n" + "\n".join(f"⏰ #{r['id']} {esc(r['title'])} · {deadline_label(r)}"
                                                          for r in due))
    missing = [label for k, label in doc_config()["documents"].items() if not doc_ready(conn, k)]
    if missing:
        lines.append(f"📄 <b>Documents not ready</b>: {esc(' · '.join(missing[:6]))}"
                     + (" …" if len(missing) > 6 else "") + "\nMark one done: /ready sop (see /docs)")
    lines.append(f"<i>API cost: ${week_cost:.2f} this week ({week_searches} searches) · ${month_cost:.2f} this month</i>")
    lines.append("📝 <b>Weekly check-in</b>. Reply in one message:\n"
                 "1. What did you ship or finish?\n2. What did you apply to?\n"
                 "3. What are you working on?\n4. Next milestone?")
    telegram.send("\n\n".join(lines))
    kv_set(conn, "checkin_open", now())


# ------------------------------------------------------------------ entry points

def daily():
    conn = connect()
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        if kv_get(conn, "warned_no_key") != today().isoformat():
            telegram.send("⚠️ Daily discovery is paused: no Claude API key yet. Add ANTHROPIC_API_KEY to the "
                          ".env file on the server and I'll start searching the next morning.")
            kv_set(conn, "warned_no_key", today().isoformat())
        send_reminders(conn)
        return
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
