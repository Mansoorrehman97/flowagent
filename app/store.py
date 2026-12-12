"""SQLite persistence: documents, audit events, system-of-record, feedback.

Swap for Firestore/BigQuery in production; the function surface stays the same.
"""
import json
import os
import sqlite3
import threading
import time

from . import config

_lock = threading.RLock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT, source TEXT, path TEXT, content_hash TEXT,
  received_at REAL, finished_at REAL, text TEXT,
  status TEXT DEFAULT 'queued', stage TEXT DEFAULT 'queued',
  doc_type TEXT, relevant INTEGER, priority INTEGER, class_conf REAL,
  entities TEXT, decision TEXT, reasons TEXT, retries INTEGER DEFAULT 0,
  human_touched INTEGER DEFAULT 0, label_type TEXT, label_relevant INTEGER
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id INTEGER, stage TEXT, status TEXT, started REAL, ms REAL,
  message TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id INTEGER, entity TEXT, metric TEXT, commodity TEXT, period TEXT,
  value REAL, unit TEXT, raw_value TEXT, raw_unit TEXT, raw_metric TEXT, raw_period TEXT,
  source_quote TEXT, confidence REAL, status TEXT, issues TEXT, created_at REAL
);
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, payload TEXT, created_at REAL
);
CREATE TABLE IF NOT EXISTS aliases (raw TEXT PRIMARY KEY, standard TEXT, created_at REAL);
"""

JSON_COLS = {"entities", "reasons", "detail", "issues", "payload"}


def _db():
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
    return _conn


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
        return [_decode(r) for r in _db().execute(sql, args).fetchall()]


def one(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def ex(sql, args=()):
    with _lock:
        cur = _db().execute(sql, args)
        _db().commit()
        return cur.lastrowid


def _enc(v):
    return json.dumps(v) if isinstance(v, (dict, list)) else v


def insert(table, **fields):
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    return ex(f"INSERT INTO {table} ({cols}) VALUES ({marks})", [_enc(v) for v in fields.values()])


def update(table, row_id, **fields):
    sets = ", ".join(f"{k} = ?" for k in fields)
    ex(f"UPDATE {table} SET {sets} WHERE id = ?", [_enc(v) for v in fields.values()] + [row_id])


def claim_next():
    """Atomically take the highest-priority queued document (serverless mode)."""
    with _lock:
        row = _db().execute("SELECT id FROM documents WHERE status = 'queued' "
                            "ORDER BY IFNULL(priority, 0) DESC, id LIMIT 1").fetchone()
        if not row:
            return None
        cur = _db().execute("UPDATE documents SET status = 'processing' WHERE id = ? AND status = 'queued'", (row[0],))
        _db().commit()
        return row[0] if cur.rowcount else None


def log_event(doc_id, stage, status, started, message="", detail=None):
    insert("events", doc_id=doc_id, stage=stage, status=status, started=started,
           ms=round((time.time() - started) * 1000, 1), message=message, detail=detail or {})


def aliases():
    return {r["raw"]: r["standard"] for r in q("SELECT raw, standard FROM aliases")}


def reset():
    with _lock:
        for t in ("documents", "events", "records", "feedback", "aliases"):
            _db().execute(f"DELETE FROM {t}")
        _db().execute("DELETE FROM sqlite_sequence")
        _db().commit()
