"""python -m radar <command>

  serve     always-on: instant replies + built-in daily/weekly schedule (for a server)
  daily     collect, triage, evaluate, alert, digest, reminders, watchlist
  bot       process Telegram commands you've sent since the last run
  weekly    weekly report + check-in prompt
  whoami    print the chat id of whoever messaged the bot (for TELEGRAM_CHAT_ID)
  dry-run   collect + triage + evaluate, print results, send nothing
"""
import logging
import os
import sys
from pathlib import Path


def load_env():
    env = Path(__file__).resolve().parent.parent / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


def main():
    load_env()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    from . import bot, pipeline, telegram
    from .db import connect

    if cmd == "serve":
        from . import serve
        serve.run()
    elif cmd == "daily":
        bot.process()
        pipeline.daily()
    elif cmd == "bot":
        bot.process()
    elif cmd == "weekly":
        bot.process()
        pipeline.weekly_report(connect())
    elif cmd == "whoami":
        for u in telegram.updates(0):
            chat = (u.get("message") or {}).get("chat", {})
            print(chat.get("id"), chat.get("first_name"), chat.get("username"))
    elif cmd == "dry-run":
        conn = connect()
        n = pipeline.collect(conn)
        pipeline.triage_new(conn)
        pipeline.evaluate_triaged(conn)
        rows = conn.execute("SELECT * FROM opportunities WHERE status='evaluated' ORDER BY score DESC").fetchall()
        print(f"\n{n} new candidates, {len(rows)} evaluated as opportunities:\n")
        for r in rows:
            print(f"#{r['id']:>4} {r['score']:>3} {r['tier']:<6} {r['category']:<12} {r['deadline'] or '-':<10} "
                  f"{r['eligibility']:<10} {r['title'][:70]}")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
