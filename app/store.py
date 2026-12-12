"""Persistence: documents, audit events, system-of-record, feedback, aliases, LLM cache.

Two backends behind one small API (q / one / ex / insert / update):
* Postgres when DATABASE_URL (or POSTGRES_URL) is set, e.g. Neon on Vercel, so every
  serverless instance shares the same state;
* SQLite otherwise (local runs, single-instance containers).
SQL in the app is written once with "?" placeholders and portable syntax (COALESCE,
ON CONFLICT upserts); this module translates placeholders for Postgres.
"""
import json
import os
import sqlite3
import threading
import time

from . import config

PG_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL")
IS_PG = bool(PG_URL)

_lock = threading.RLock()
_conn = None

_TABLES = {
    "documents": """
  id {pk},
  filename TEXT, source TEXT, path TEXT, content_hash TEXT,
  received_at {real}, finished_at {real}, text TEXT,
  status TEXT DEFAULT 'queued', stage TEXT DEFAULT 'queued',
  doc_type TEXT, relevant INTEGER, priority INTEGER, class_conf {real},
  entities TEXT, decision TEXT, reasons TEXT, retries INTEGER DEFAULT 0,
  human_touched INTEGER DEFAULT 0, label_type TEXT, label_relevant INTEGER""",
    "events": """
  id {pk},
  doc_id INTEGER, stage TEXT, status TEXT, started {real}, ms {real},
  message TEXT, detail TEXT""",
    "records": """
  id {pk},
  doc_id INTEGER, entity TEXT, metric TEXT, commodity TEXT, period TEXT,
  value {real}, unit TEXT, raw_value TEXT, raw_unit TEXT, raw_metric TEXT, raw_period TEXT,
  source_quote TEXT, confidence {real}, status TEXT, issues TEXT, created_at {real}""",
    "feedback": """
  id {pk}, kind TEXT, payload TEXT, created_at {real}""",
    "aliases": """
  raw TEXT PRIMARY KEY, standard TEXT, created_at {real}""",
    "llm_cache": """
  key TEXT PRIMARY KEY, model TEXT, response TEXT, created_at {real}""",
}
RESETTABLE = ("documents", "events", "records", "feedback", "aliases")  # llm_cache survives Reset

JSON_COLS = {"entities", "reasons", "detail", "issues", "payload"}


def _schema():
    pk = "BIGSERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real = "DOUBLE PRECISION" if IS_PG else "REAL"
    return [f"CREATE TABLE IF NOT EXISTS {t} ({cols.format(pk=pk, real=real)})" for t, cols in _TABLES.items()]


def _connect():
    if IS_PG:
        import psycopg
        from psycopg.rows import dict_row
        c = psycopg.connect(PG_URL, autocommit=True, row_factory=dict_row, connect_timeout=15)
        for stmt in _schema():
            c.execute(stmt)
        return c
    os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    for stmt in _schema():
        c.execute(stmt)
    c.commit()
    return c


def _db():
    global _conn
    if _conn is None or (IS_PG and _conn.closed):
        _conn = _connect()
    return _conn


def _sql(sql):
    return sql.replace("?", "%s") if IS_PG else sql


def _run(sql, args=()):
    """Execute with one reconnect on a dropped Postgres connection (serverless instances idle a lot)."""
    global _conn
    with _lock:
        for attempt in (0, 1):
            try:
                cur = _db().execute(_sql(sql), tuple(args))
                if not IS_PG:
                    _db().commit()
                return cur
            except Exception as e:
                if IS_PG and attempt == 0 and e.__class__.__name__ in ("OperationalError", "InterfaceError"):
                    _conn = None
                    continue
                raise


def _decode(row):
    d = dict(row)
    for k in JSON_COLS & d.keys():
        if d[k]:
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


def q(sql, args=()):
    with _lock:
        cur = _run(sql, args)
        return [_decode(r) for r in cur.fetchall()]


def one(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def ex(sql, args=()):
    with _lock:
        return _run(sql, args).rowcount


def _enc(v):
    return json.dumps(v) if isinstance(v, (dict, list)) else v


def insert(table, **fields):
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    vals = [_enc(v) for v in fields.values()]
    with _lock:
        if IS_PG:
            return _run(f"INSERT INTO {table} ({cols}) VALUES ({marks}) RETURNING id", vals).fetchone()["id"]
        return _run(f"INSERT INTO {table} ({cols}) VALUES ({marks})", vals).lastrowid


def update(table, row_id, **fields):
    sets = ", ".join(f"{k} = ?" for k in fields)
    ex(f"UPDATE {table} SET {sets} WHERE id = ?", [_enc(v) for v in fields.values()] + [row_id])


def upsert(table, key_col, **fields):
    """INSERT ... ON CONFLICT DO UPDATE (valid in both Postgres and SQLite >= 3.24)."""
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    sets = ", ".join(f"{k} = excluded.{k}" for k in fields if k != key_col)
    ex(f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT ({key_col}) DO UPDATE SET {sets}",
       [_enc(v) for v in fields.values()])


def insert_ignore(table, key_col, **fields):
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    ex(f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT ({key_col}) DO NOTHING",
       [_enc(v) for v in fields.values()])


def claim_next():
    """Atomically take the highest-priority queued document (serverless mode)."""
    order = "ORDER BY COALESCE(priority, 0) DESC, id LIMIT 1"
    with _lock:
        if IS_PG:  # safe across instances and concurrent browser loops
            row = _run("UPDATE documents SET status = 'processing' WHERE id = ("
                       f"SELECT id FROM documents WHERE status = 'queued' {order} FOR UPDATE SKIP LOCKED"
                       ") RETURNING id").fetchone()
            return row["id"] if row else None
        row = _run(f"SELECT id FROM documents WHERE status = 'queued' {order}").fetchone()
        if not row:
            return None
        cur = _run("UPDATE documents SET status = 'processing' WHERE id = ? AND status = 'queued'", (row[0],))
        return row[0] if cur.rowcount else None


def log_event(doc_id, stage, status, started, message="", detail=None):
    insert("events", doc_id=doc_id, stage=stage, status=status, started=started,
           ms=round((time.time() - started) * 1000, 1), message=message, detail=detail or {})


def aliases():
    return {r["raw"]: r["standard"] for r in q("SELECT raw, standard FROM aliases")}


def reset():
    with _lock:
        if IS_PG:
            _run("TRUNCATE " + ", ".join(RESETTABLE) + " RESTART IDENTITY")
        else:
            for t in RESETTABLE:
                _run(f"DELETE FROM {t}")
            _run("DELETE FROM sqlite_sequence WHERE name IN (" + ", ".join(f"'{t}'" for t in RESETTABLE) + ")")


def backend():
    return "postgres" if IS_PG else "sqlite"
