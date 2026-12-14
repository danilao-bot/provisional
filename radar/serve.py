"""Always-on mode for a server: instant replies plus a built-in scheduler.

    python -m radar serve

- Long-polls Telegram, so replies arrive in a second or two.
- Runs the daily discovery at 06:00 Lagos time and the weekly report on Sunday at 18:00,
  each in a background thread so the bot keeps answering while they run.
- Sends 3-week follow-up nudges for applications.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import bot, pipeline, telegram
from .converse import due_followups
from .db import connect, kv_get, kv_set

log = logging.getLogger("radar")
LAGOS = timezone(timedelta(hours=1))
DAILY_AT = 6          # hour, Lagos time
WEEKLY_AT = (6, 18)   # (weekday: Sunday=6, hour)

_job_lock = threading.Lock()  # never run two heavy jobs at once


def _run_job(name: str, fn):
    def wrapper():
        if not _job_lock.acquire(blocking=False):
            log.info("%s skipped: another job is running", name)
            return
        try:
            log.info("%s started", name)
            fn()
            log.info("%s finished", name)
        except Exception as e:
            log.exception("%s failed", name)
            try:
                telegram.send(f"⚠️ The {name} run failed: {telegram.esc(e)}\nI'll try again at the next scheduled time.")
            except Exception:
                pass
        finally:
            _job_lock.release()
    threading.Thread(target=wrapper, name=name, daemon=True).start()


def _weekly():
    conn = connect()
    try:
        pipeline.weekly_report(conn)
    finally:
        conn.close()


def _daily():
    pipeline.daily()
    conn = connect()  # follow-ups run after discovery, in the same job, so they're never skipped
    try:
        due_followups(conn)
    finally:
        conn.close()


def check_schedule(conn):
    t = datetime.now(LAGOS)
    day = t.date().isoformat()
    if t.hour >= DAILY_AT and kv_get(conn, "sched:daily") != day:
        kv_set(conn, "sched:daily", day)
        _run_job("daily discovery", _daily)
    week = t.strftime("%G-W%V")
    if t.weekday() == WEEKLY_AT[0] and t.hour >= WEEKLY_AT[1] and kv_get(conn, "sched:weekly") != week:
        kv_set(conn, "sched:weekly", week)
        _run_job("weekly report", _weekly)


def run():
    conn = connect()
    me = str(telegram.chat_id())
    offset = int(kv_get(conn, "tg_offset", "0"))
    log.info("radar serving; daily at %02d:00 Lagos time", DAILY_AT)
    backoff = 1
    while True:
        try:
            check_schedule(conn)
            for upd in telegram.updates(offset, wait=50):
                offset = upd["update_id"] + 1
                kv_set(conn, "tg_offset", offset)
                bot.process_update(conn, upd, me)
            backoff = 1
        except KeyboardInterrupt:
            raise
        except Exception as e:  # network blips, Telegram restarts: wait and carry on
            log.warning("poll error: %s (retrying in %ss)", e, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
