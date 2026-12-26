"""SQLite storage of the write monitor: hourly sums, the latest commands and the watched devices.

Every method opens its own connection and runs in one transaction. A damaged file raises
``sqlite3.DatabaseError`` and is left as it is; it is never replaced.
"""
from contextlib import closing
import sqlite3

# Hourly sums are kept this long; the list of latest commands holds this many.
RETENTION_DAYS = 400
RECENT = 100
# A file locked by another process makes a request give up after this long.
TIMEOUT_S = 2
SCHEMA = (
    'CREATE TABLE IF NOT EXISTS hourly (hour INTEGER NOT NULL, device TEXT NOT NULL, setting TEXT NOT NULL, '
    'count INTEGER NOT NULL, changed INTEGER NOT NULL, PRIMARY KEY (hour, device, setting))',
    'CREATE INDEX IF NOT EXISTS hourly_device ON hourly (device, hour)',
    'CREATE TABLE IF NOT EXISTS recent (id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL, '
    'device TEXT NOT NULL, setting TEXT NOT NULL, value TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS devices (device TEXT PRIMARY KEY, since INTEGER NOT NULL)',
)


class WriteLog:
    def __init__(self, path):
        self.path = path

    def _run(self, work):
        with closing(sqlite3.connect(self.path, timeout=TIMEOUT_S)) as db, db:
            for statement in SCHEMA:
                db.execute(statement)
            return work(db)

    def save(self, hours, recent, devices, now):
        """Add buffered sums and commands.

        ``hours``: {(hour, device, setting): (count, changed)} with ``hour`` since the epoch (UTC),
        ``recent``: [(time, device, setting, value)], ``devices``: {device: first watched hour}.
        """
        def work(db):
            db.executemany('INSERT OR IGNORE INTO devices VALUES (?, ?)', devices.items())
            db.executemany('INSERT INTO hourly VALUES (?, ?, ?, ?, ?) ON CONFLICT (hour, device, setting) '
                           'DO UPDATE SET count = count + excluded.count, changed = changed + excluded.changed',
                           [(*key, *sums) for key, sums in hours.items()])
            db.executemany('INSERT INTO recent (time, device, setting, value) VALUES (?, ?, ?, ?)', recent)
            db.execute('DELETE FROM recent WHERE id <= (SELECT MAX(id) FROM recent) - ?', (RECENT,))
            db.execute('DELETE FROM hourly WHERE hour < ?', (int(now // 3600) - RETENTION_DAYS * 24,))
        self._run(work)

    def devices(self):
        """{device: first watched hour}."""
        return self._run(lambda db: dict(db.execute('SELECT device, since FROM devices')))

    def totals(self, since):
        """{device: number of commands since the hour ``since``}."""
        return self._run(lambda db: dict(db.execute(
            'SELECT device, SUM(count) FROM hourly WHERE hour >= ? GROUP BY device', (since,))))

    def hours(self, device):
        """{(hour, setting): (count, changed)} of one device."""
        return self._run(lambda db: {(hour, setting): (count, changed) for hour, setting, count, changed in db.execute(
            'SELECT hour, setting, count, changed FROM hourly WHERE device = ?', (device,))})

    def latest(self):
        """The latest commands as [(time, device, setting, value)], oldest first."""
        return self._run(lambda db: list(db.execute(
            'SELECT time, device, setting, value FROM recent ORDER BY id DESC LIMIT ?', (RECENT,))))[::-1]
