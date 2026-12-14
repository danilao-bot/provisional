"""SQLite storage. One file (data/radar.db) holds everything."""
import json
import re
import sqlite3
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "radar.db"

# Lifecycle: new -> dropped | evaluated -> shortlisted -> preparing -> applied
#            -> accepted | rejected | withdrawn ; also skipped, expired
ACTIVE = ("shortlisted", "preparing", "applied")

SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    source TEXT NOT NULL,
    published TEXT,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    drop_reason TEXT,
    category TEXT,
    organization TEXT,
    deadline TEXT,               -- ISO date or NULL when unknown / rolling
    eligibility TEXT,            -- eligible | likely | unclear | ineligible
    eligibility_note TEXT,
    score INTEGER,
    tier TEXT,                   -- high | medium | low
    why TEXT,                    -- JSON list of reasons
    value TEXT,
    next_step TEXT,
    location TEXT,
    found_at TEXT NOT NULL,
    evaluated_at TEXT,
    alerted INTEGER NOT NULL DEFAULT 0,
    digested INTEGER NOT NULL DEFAULT 0,
    feedback TEXT,               -- good | bad
    status_changed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_opp_status ON opportunities(status);
CREATE INDEX IF NOT EXISTS idx_opp_deadline ON opportunities(deadline);

CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    content_hash TEXT,
    last_text TEXT,
    last_checked TEXT,
    last_changed TEXT
);

CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,          -- log | checkin | win
    text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders_sent (
    opp_id INTEGER NOT NULL REFERENCES opportunities(id),
    days_before INTEGER NOT NULL,
    PRIMARY KEY (opp_id, days_before)
);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY,
    opp_id INTEGER NOT NULL REFERENCES opportunities(id),
    due TEXT NOT NULL,           -- ISO date
    sent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    purpose TEXT NOT NULL,        -- triage | evaluate | search | watch
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    searches INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_at ON api_usage(at);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today() -> date:
    return datetime.now(timezone.utc).date()


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)  # the bot and the daily job may write at once
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def kv_get(conn, key, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn, key, value):
    conn.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))
    conn.commit()


_TRACKING = re.compile(r"^(utm_|fbclid|gclid|ref$|mc_)")


def normalize_url(url: str) -> str:
    p = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(p.query) if not _TRACKING.match(k)])
    path = p.path.rstrip("/") or "/"
    return urlunsplit((p.scheme.lower() or "https", p.netloc.lower().removeprefix("www."), path, query, ""))


def title_key(title: str) -> str:
    t = title.lower()
    t = re.sub(r"\b20\d\d(/\d\d)?\b|\(.*?\)|apply now|call for applications", " ", t)
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def is_duplicate(conn, url: str, tkey: str) -> bool:
    if conn.execute("SELECT 1 FROM opportunities WHERE url=?", (url,)).fetchone():
        return True
    # Aggregators repost the same programme under slightly different titles.
    recent = conn.execute(
        "SELECT title_key FROM opportunities WHERE found_at >= date('now','-45 days')").fetchall()
    return any(SequenceMatcher(None, tkey, r["title_key"]).ratio() > 0.9 for r in recent)


def add_candidate(conn, url, title, source, published, summary) -> int | None:
    url = normalize_url(url)
    tkey = title_key(title)
    if not tkey or is_duplicate(conn, url, tkey):
        return None
    cur = conn.execute(
        "INSERT INTO opportunities(url,title,title_key,source,published,summary,found_at) VALUES(?,?,?,?,?,?,?)",
        (url, title.strip(), tkey, source, published, summary, now()))
    conn.commit()
    return cur.lastrowid


def set_status(conn, opp_id: int, status: str):
    conn.execute("UPDATE opportunities SET status=?, status_changed_at=? WHERE id=?", (status, now(), opp_id))
    conn.commit()


def get(conn, opp_id: int):
    return conn.execute("SELECT * FROM opportunities WHERE id=?", (opp_id,)).fetchone()


def reasons(row) -> list[str]:
    try:
        return json.loads(row["why"] or "[]")
    except json.JSONDecodeError:
        return []


def days_left(row) -> int | None:
    if not row["deadline"]:
        return None
    try:
        return (date.fromisoformat(row["deadline"]) - today()).days
    except ValueError:
        return None


def expire_past_deadlines(conn):
    conn.execute(
        "UPDATE opportunities SET status='expired', status_changed_at=? "
        "WHERE status IN ('evaluated','shortlisted','preparing') AND deadline IS NOT NULL AND deadline < ?",
        (now(), today().isoformat()))
    conn.commit()


# USD per million tokens (input, output). Cache reads bill ~0.1x input, cache writes ~1.25x.
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
SEARCH_PRICE = 0.01  # USD per web search


def record_usage(purpose: str, model: str, usage) -> float:
    """Log one API response's usage and return its estimated cost in USD."""
    def n(name):
        return getattr(usage, name, None) or 0
    stu = getattr(usage, "server_tool_use", None)
    searches = (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
    inp, out = PRICES.get(model, PRICES["claude-opus-5-5"])
    cost = (n("input_tokens") * inp + n("output_tokens") * out
            + n("cache_read_input_tokens") * inp * 0.1 + n("cache_creation_input_tokens") * inp * 1.25) / 1e6
    cost += searches * SEARCH_PRICE
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO api_usage(at,purpose,model,input_tokens,output_tokens,cache_read_tokens,"
            "cache_write_tokens,searches,cost_usd) VALUES(?,?,?,?,?,?,?,?,?)",
            (now(), purpose, model, n("input_tokens"), n("output_tokens"), n("cache_read_input_tokens"),
             n("cache_creation_input_tokens"), searches, cost))
        conn.commit()
    finally:
        conn.close()
    return cost


def spend(conn, since_sql: str) -> tuple[float, int]:
    """(USD, searches) since an SQLite date expression, e.g. "date('now','-7 days')"."""
    row = conn.execute(f"SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(searches),0) FROM api_usage "
                       f"WHERE at >= {since_sql}").fetchone()
    return row[0], row[1]
