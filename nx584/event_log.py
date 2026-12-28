"""Persistent panel journal. Only the controller thread writes to this store."""

from collections import deque
from contextlib import closing
import logging
from pathlib import Path
import sqlite3
import time


LOG = logging.getLogger('event_log')
MAX_PENDING = 1024
SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    received_at TEXT NOT NULL,
    event TEXT NOT NULL,
    event_type INTEGER NOT NULL,
    number INTEGER NOT NULL,
    partition_number INTEGER NOT NULL,
    zone_user_device INTEGER,
    reportable INTEGER NOT NULL CHECK (reportable IN (0, 1))
);
CREATE INDEX IF NOT EXISTS panel_events_timestamp ON panel_events(timestamp);
CREATE INDEX IF NOT EXISTS panel_events_code_id ON panel_events(event_type, id);
CREATE INDEX IF NOT EXISTS panel_events_received
    ON panel_events(julianday(received_at));
"""
INSERT = """
INSERT INTO panel_events
    (timestamp, received_at, event, event_type, number, partition_number,
     zone_user_device, reportable)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""


def from_config(config, configfile):
    try:
        if not config.getboolean('config', 'event_log_enabled', raw=True,
                                 fallback=True):
            return None
    except ValueError:
        LOG.warning('Invalid event_log_enabled, disabling panel history')
        return None
    try:
        days = config.getint('config', 'event_log_retention_days', raw=True,
                             fallback=0)
        if not 0 <= days <= 2**63 - 1:
            raise ValueError
    except ValueError:
        LOG.warning('Invalid event_log_retention_days, keeping all events')
        days = 0
    filename = config.get('config', 'event_log_db', raw=True, fallback='')
    path = Path(configfile).absolute().parent / (filename or 'nx584-events.db')
    return EventLog(path, days)


class EventLog:
    def __init__(self, path, retention_days=0):
        self.path = Path(path).absolute()
        self.retention_days = retention_days
        self._pending = deque()
        self._available = False
        self._flush()

    def append(self, event, received_at):
        # Snapshot only journal fields, before extensions can modify the event.
        if len(self._pending) >= MAX_PENDING:
            LOG.error('Panel history backlog full, dropping incoming record',
                      extra={'error_description': 'Panel history backlog full'})
            return
        target = event.zone_user_device
        if event.event_type in event.NONE_EVENT_CODES:
            target = None
        self._pending.append((
            event.timestamp.isoformat(), received_at.isoformat(),
            event.event_string, event.event_type, event.number,
            event.partition_number, target, event.reportable,
        ))
        if self._available:
            self._flush()
        else:
            self.maintain()

    def maintain(self):
        """Retry failed transactions and expire old events even on quiet panels."""
        if time.monotonic() >= self._next_maintenance:
            self._flush()

    def _flush(self):
        try:
            # Keep lock waits short on the panel thread. sqlite3's timeout
            # installs a busy timeout on each independent connection.
            with closing(sqlite3.connect(self.path, timeout=0.1)) as db:
                if not self._available:
                    db.execute('PRAGMA journal_mode=WAL')
                    db.executescript(SCHEMA)
                with db:
                    if self._pending:
                        db.executemany(INSERT, self._pending)
                    if self.retention_days:
                        db.execute(
                            "DELETE FROM panel_events WHERE "
                            "julianday(received_at) < julianday('now') - ?",
                            (self.retention_days,))
                self._pending.clear()
        except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
            self._available = False
            self._next_maintenance = time.monotonic() + 5
            LOG.error('Cannot write panel history, retrying in 5s: %s', exc,
                      extra={'error_description': 'Cannot write panel history'})
            return
        self._available = True
        self._next_maintenance = (time.monotonic() + 3600
                                  if self.retention_days else float('inf'))

    def read(self, limit, after_id=None, before_id=None, event_type=None,
             start=None, end=None):
        """Read a single snapshot, returning (records, has_more)."""
        if not self._available:
            raise sqlite3.OperationalError('Panel history unavailable')
        clauses = []
        params = []
        for clause, value in (('id > ?', after_id), ('id < ?', before_id),
                              ('event_type = ?', event_type),
                              ('timestamp >= ?', start), ('timestamp < ?', end)):
            if value is not None:
                clauses.append(clause)
                params.append(value)
        if self.retention_days:
            clauses.append("julianday(received_at) >= julianday('now') - ?")
            params.append(self.retention_days)
        sql = ('SELECT id, timestamp, received_at, event, event_type, number, '
               'partition_number, zone_user_device, reportable FROM panel_events')
        if clauses:
            sql += ' WHERE ' + ' AND '.join(clauses)
        sql += ' ORDER BY id ASC' if after_id is not None else ' ORDER BY id DESC'
        sql += ' LIMIT ?'
        params.append(limit + 1)
        # Flask threads never share connections or create a missing database.
        uri = self.path.as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(sql, params).fetchall()
        records = [dict(row) for row in rows[:limit]]
        for record in records:
            record['reportable'] = bool(record['reportable'])
        return records, len(rows) > limit
