"""Run state and the content-addressed cache, both in SQLite (standard library only).

One connection per Store, shared by all threads behind a lock (single writer);
WAL lets a second process (status, eval) read while a run writes.
"""
import json
import os
import sqlite3
import threading
import time
import uuid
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
# Columns added after the first release; older state databases are migrated in place.
LATER_COLUMNS = {'papers': {'run_id': 'TEXT', 'run_kind': 'TEXT', 'started_at': 'TEXT', 'finished_at': 'TEXT',
                            'wall_seconds': 'REAL'},
                 'calls': {'run_id': 'TEXT'}}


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
    """papers / units / calls. Every call made while a paper's run is open carries that run's id,
    so one run's model use can be summed without counting earlier runs of the same paper."""

    def __init__(self, path):
        super().__init__(path)
        self.open_runs = {}
        with self.lock:
            for table, columns in LATER_COLUMNS.items():
                present = {row[1] for row in self.connection.execute(f'PRAGMA table_info({table})')}
                for name, kind in columns.items():
                    if name not in present:
                        self.connection.execute(f'ALTER TABLE {table} ADD COLUMN {name} {kind}')
            self.connection.commit()

    def begin(self, entry_key, kind):
        """Open a processing run of one paper (extract or review); returns its id."""
        run_id = f'{kind}-{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")}-{uuid.uuid4().hex[:8]}'
        self.open_runs[entry_key] = {'id': run_id, 'kind': kind, 'started_at': now(), 'clock': time.monotonic()}
        self.paper(entry_key, run_id=run_id, run_kind=kind, started_at=self.open_runs[entry_key]['started_at'],
                   finished_at=None, wall_seconds=None)
        return run_id

    def finish(self, entry_key):
        """Close the paper's open run; returns the processing.runs record of log.json (None if none is open)."""
        run = self.open_runs.pop(entry_key, None)
        if run is None:
            return None
        finished, wall = now(), round(time.monotonic() - run['clock'], 3)
        self.paper(entry_key, finished_at=finished, wall_seconds=wall)
        rows = self.execute(
            "SELECT model, cache_hit, seconds, prompt_tokens, cached_tokens, completion_tokens FROM calls "
            "WHERE entry_key=? AND run_id=? AND stage != 'parse'", (entry_key, run['id']))
        live = [row for row in rows if not row['cache_hit']]
        return {'kind': run['kind'], 'started_at': run['started_at'], 'finished_at': finished,
                'wall_seconds': wall, 'model_calls': len(live), 'cache_hits': len(rows) - len(live),
                'model_seconds': round(sum(row['seconds'] or 0 for row in live), 3),
                'prompt_tokens': sum(row['prompt_tokens'] or 0 for row in live),
                'cached_tokens': sum(row['cached_tokens'] or 0 for row in live),
                'completion_tokens': sum(row['completion_tokens'] or 0 for row in live),
                'models': sorted({row['model'] for row in rows if row['model']})}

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
        run = self.open_runs.get(entry_key)
        self.execute('INSERT INTO calls(entry_key, unit_id, stage, model, prompt_tokens, completion_tokens, '
                     'cached_tokens, seconds, cache_hit, created_at, run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                     (entry_key, unit_id, stage, model, usage.get('prompt_tokens', 0),
                      usage.get('completion_tokens', 0), usage.get('cached_tokens', 0),
                      round(seconds, 3), int(cache_hit), now(), run['id'] if run else None))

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
