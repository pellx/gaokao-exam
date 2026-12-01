"""Run state and the content-addressed cache, both in SQLite (standard library only).

One connection per Store, shared by all threads behind a lock (single writer);
WAL lets a second process (status, eval) read while a run writes.
"""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

TABLES = """
CREATE TABLE IF NOT EXISTS papers(
  entry_key TEXT PRIMARY KEY, output_dir TEXT, status TEXT, mode TEXT, detail TEXT,
  written_digest TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS units(
  entry_key TEXT, unit_id TEXT, kind TEXT, label TEXT, status TEXT, tier TEXT, risk REAL,
  rounds INTEGER, audit TEXT, detail TEXT, updated_at TEXT, PRIMARY KEY(entry_key, unit_id));
CREATE TABLE IF NOT EXISTS calls(
  id INTEGER PRIMARY KEY, entry_key TEXT, unit_id TEXT, stage TEXT, model TEXT,
  prompt_tokens INTEGER, completion_tokens INTEGER, cached_tokens INTEGER,
  seconds REAL, cache_hit INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, value TEXT, created_at TEXT);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class Database:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path), check_same_thread=False, timeout=60)
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.connection.execute('PRAGMA journal_mode=WAL')
            self.connection.executescript(TABLES)
            self.connection.commit()

    def execute(self, sql, values=()):
        with self.lock:
            cursor = self.connection.execute(sql, values)
            self.connection.commit()
            return [dict(row) for row in cursor.fetchall()]

    def close(self):
        with self.lock:
            self.connection.close()


class Cache(Database):
    """Model responses and other derived results keyed by sha256 of their inputs."""

    def get(self, key):
        rows = self.execute('SELECT value FROM cache WHERE key=?', (key,))
        return json.loads(rows[0]['value']) if rows else None

    def put(self, key, value):
        self.execute('INSERT OR REPLACE INTO cache(key, value, created_at) VALUES(?,?,?)',
                     (key, json.dumps(value, ensure_ascii=False), now()))


class Store(Database):
    def _upsert(self, table, keys, fields):
        fields = {**keys, **fields, 'updated_at': now()}
        names = ', '.join(fields)
        updates = ', '.join(f'{name}=excluded.{name}' for name in fields if name not in keys)
        self.execute(f'INSERT INTO {table}({names}) VALUES({", ".join("?" * len(fields))}) '
                     f'ON CONFLICT({", ".join(keys)}) DO UPDATE SET {updates}', list(fields.values()))

    def paper(self, entry_key, **fields):
        self._upsert('papers', {'entry_key': entry_key}, fields)

    def unit(self, entry_key, unit_id, **fields):
        self._upsert('units', {'entry_key': entry_key, 'unit_id': unit_id}, fields)

    def get_paper(self, entry_key):
        rows = self.execute('SELECT * FROM papers WHERE entry_key=?', (entry_key,))
        return rows[0] if rows else {}

    def units(self, entry_key):
        return self.execute('SELECT * FROM units WHERE entry_key=? ORDER BY unit_id', (entry_key,))

    def call(self, entry_key, unit_id, stage, model, usage, seconds, cache_hit):
        usage = usage or {}
        self.execute('INSERT INTO calls(entry_key, unit_id, stage, model, prompt_tokens, completion_tokens, '
                     'cached_tokens, seconds, cache_hit, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                     (entry_key, unit_id, stage, model, usage.get('prompt_tokens', 0),
                      usage.get('completion_tokens', 0), usage.get('cached_tokens', 0),
                      round(seconds, 3), int(cache_hit), now()))

    def summary(self):
        audits = self.execute("SELECT audit, COUNT(*) AS n FROM units WHERE audit IS NOT NULL GROUP BY audit")
        audited = {row['audit']: row['n'] for row in audits}
        total = sum(audited.values())
        return {
            'papers': {row['status']: row['n'] for row in self.execute(
                'SELECT status, COUNT(*) AS n FROM papers GROUP BY status ORDER BY status')},
            'units': {f"{row['status']}/{row['tier'] or '-'}": row['n'] for row in self.execute(
                'SELECT status, tier, COUNT(*) AS n FROM units GROUP BY status, tier ORDER BY status, tier')},
            'stages': {row['stage']: {key: row[key] for key in row if key != 'stage'} for row in self.execute(
                'SELECT stage, COUNT(*) AS calls, SUM(cache_hit) AS cache_hits, SUM(seconds) AS seconds, '
                'SUM(prompt_tokens) AS prompt_tokens, SUM(cached_tokens) AS cached_tokens, '
                'SUM(completion_tokens) AS completion_tokens FROM calls GROUP BY stage ORDER BY stage')},
            'audit': {'sampled': total, 'missed': audited.get('miss', 0),
                      'miss_rate': round(audited.get('miss', 0) / total, 4) if total else None},
        }


def try_lock(handle):
    """Non-blocking exclusive OS lock; released automatically if the process dies."""
    if handle.seek(0, os.SEEK_END) == 0:
        handle.write(b'0')
        handle.flush()
    handle.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def exclusive(path):
    """Refuse to start a second controller on the same state directory."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a+b') as handle:
        if not try_lock(handle):
            raise RuntimeError(f'Another controller holds {path}')
        yield
