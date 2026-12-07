"""Durable results for read-only SQL in an explicitly resumable compose request."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import re
import sqlite3

from ...contracts import digest


VERSION = 'compose-query-checkpoint/1'
_VOLATILE_SQL = re.compile(
    r'\b(?:date|time|datetime|strftime|julianday|unixepoch|timediff|random|randomblob|'
    r'changes|total_changes|last_insert_rowid)\b\s*\(|\bcurrent_(?:date|time|timestamp)\b',
    re.IGNORECASE,
)
_SOURCE_CHANGED = 'Warehouse changed since the checkpoint. Submit a new checkpoint_id to use the new snapshot.'
_ACTIVE = ContextVar('compose_query_checkpoint', default=None)
MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_RESULTS = 48


def _source_stamp(target):
    files = []
    for path in (target, target.with_name(target.name + '-wal')):
        try:
            stat = path.stat()
        except FileNotFoundError:
            if path == target:
                raise
            files.append(None)
        else:
            files.append([stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])
    return digest(files)


class Checkpoint:
    def __init__(self, path, key, request, policy, source):
        if not isinstance(key, str) or not re.fullmatch('[a-f0-9]{32}', key):
            raise ValueError('checkpoint_id must be 32 lowercase hexadecimal characters')
        self.root = Path(path)
        self.key = key
        self.path = self.root / 'query-checkpoints' / (key + '.sqlite3')
        self.executed = 0
        self.reused = 0
        self.error = None
        self.ready = False
        self.binding = (request, policy, source)
        if self.path.is_file():
            self._initialize()

    def _initialize(self):
        request, policy, source = self.binding
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        identity = digest([VERSION, request, policy() if callable(policy) else policy, source])
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS request (slot INTEGER PRIMARY KEY CHECK(slot = 1), identity TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS sources (path TEXT PRIMARY KEY, stamp TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS queries (id TEXT PRIMARY KEY, result TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO request VALUES (1,?)', (identity,))
            self._verify_sources(db)
            if db.execute('SELECT identity FROM request WHERE slot=1').fetchone()[0] != identity:
                raise ValueError('Checkpoint belongs to a different compose request, snapshot or version')
            if source is not None:
                target = (self.root / 'semantic.sqlite3').resolve()
                db.execute('INSERT OR IGNORE INTO sources VALUES (?,?)', (str(target), _source_stamp(target)))
        self.ready = True

    @contextmanager
    def transaction(self):
        # Separate databases per request keep unrelated queries independent. A
        # writer holds this lock across the bounded read and result commit.
        with closing(sqlite3.connect(self.path, timeout=60)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            yield db

    def execute(self, target, query_inputs, run, dependencies=()):
        if self.error is not None:
            raise ValueError(self.error)
        if not self.ready:
            self._initialize()
        paths = sorted({str(Path(path).resolve()) for path in (target, *dependencies)})
        query_id = digest([paths, query_inputs])
        with self.transaction() as db:
            sources = {path: _source_stamp(Path(path)) for path in paths}
            for path, stamp in sources.items():
                saved = db.execute('SELECT stamp FROM sources WHERE path=?', (path,)).fetchone()
                if saved and saved[0] != stamp:
                    self.error = _SOURCE_CHANGED
                    raise ValueError(self.error)
            row = db.execute('SELECT result FROM queries WHERE id=?', (query_id,)).fetchone()
            if row:
                self.reused += 1
                return json.loads(row[0])
            result = run()
            if any(stamp != _source_stamp(Path(path)) for path, stamp in sources.items()):
                self.error = 'Warehouse changed during the checkpointed query. Submit a new checkpoint_id to use the new snapshot.'
                raise ValueError(self.error)
            db.executemany('INSERT OR IGNORE INTO sources VALUES (?,?)', sources.items())
            try:
                encoded = json.dumps(result, allow_nan=False)
            except (TypeError, ValueError):
                encoded = None
            size, count = db.execute('SELECT COALESCE(SUM(length(result)), 0), COUNT(*) FROM queries').fetchone()
            if encoded and count < MAX_RESULTS and size + len(encoded) <= MAX_RESULT_BYTES:
                db.execute('INSERT INTO queries VALUES (?,?)', (query_id, encoded))
        self.executed += 1
        return result

    def receipt(self):
        return {'id': self.key, 'executed_queries': self.executed, 'reused_queries': self.reused}

    def verify_sources(self):
        if self.ready:
            with self.transaction() as db:
                self._verify_sources(db)

    def _verify_sources(self, db):
        if self.error is not None:
            raise ValueError(self.error)
        for path, stamp in db.execute('SELECT path, stamp FROM sources'):
            try:
                current = _source_stamp(Path(path))
            except FileNotFoundError:
                current = None
            if current != stamp:
                raise ValueError(_SOURCE_CHANGED)


@contextmanager
def resume(path, key, request, *, policy=None, source=None):
    checkpoint = Checkpoint(path, key, request, policy, source)
    token = _ACTIVE.set(checkpoint)
    try:
        yield checkpoint
    finally:
        _ACTIVE.reset(token)


def active():
    return _ACTIVE.get() is not None


def execute(target, sql, query_inputs, run, *, dependencies=()):
    checkpoint = _ACTIVE.get()
    if checkpoint is None or _VOLATILE_SQL.search(sql):
        return run()
    return checkpoint.execute(target, query_inputs, run, dependencies)


def verify_sources():
    checkpoint = _ACTIVE.get()
    if checkpoint:
        checkpoint.verify_sources()
