from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import time

from .schema import ContractError, checksum, encode


DDL = '''
CREATE TABLE IF NOT EXISTS heads (id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS releases (
    revision INTEGER PRIMARY KEY, parent INTEGER NOT NULL, restored_from INTEGER,
    reason TEXT NOT NULL, published INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS profiles (
    stage TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL, rows TEXT NOT NULL,
    PRIMARY KEY (stage, revision));
CREATE TABLE IF NOT EXISTS bindings (
    release INTEGER NOT NULL REFERENCES releases(revision), stage TEXT NOT NULL, profile INTEGER NOT NULL,
    PRIMARY KEY (release, stage), FOREIGN KEY (stage, profile) REFERENCES profiles(stage, revision));
CREATE TABLE IF NOT EXISTS postings (
    stage TEXT NOT NULL, profile INTEGER NOT NULL, token TEXT NOT NULL, ref TEXT NOT NULL,
    PRIMARY KEY(stage, profile, token, ref), FOREIGN KEY (stage, profile) REFERENCES profiles(stage, revision));
CREATE TABLE IF NOT EXISTS withdrawals (
    ref TEXT PRIMARY KEY, blocked INTEGER NOT NULL CHECK (blocked IN (0, 1)), revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS commands (command_id TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lookups (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, revision INTEGER NOT NULL, thread TEXT,
    clue TEXT, scope TEXT NOT NULL, location TEXT, search_at INTEGER NOT NULL, count INTEGER NOT NULL,
    experiment TEXT, arm TEXT, outcome_epoch TEXT);
CREATE INDEX IF NOT EXISTS conversation_latest ON lookups(actor, thread, id DESC);
CREATE INDEX IF NOT EXISTS lookup_dimensions ON lookups(experiment, arm, outcome_epoch, scope, location);
CREATE TABLE IF NOT EXISTS feedback (
    exposure INTEGER NOT NULL REFERENCES lookups(id), event TEXT NOT NULL,
    success INTEGER NOT NULL, elapsed INTEGER NOT NULL, recorded INTEGER NOT NULL,
    PRIMARY KEY(exposure, event), UNIQUE(exposure));
INSERT OR IGNORE INTO heads VALUES (1, 0);
INSERT OR IGNORE INTO releases VALUES (0, 0, NULL, 'initial', 0);
'''


class StewardshipRegister:
    def __init__(self, filename):
        self.filename = Path(filename)
        self.filename.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(DDL)
            self.migrate(db)

    @staticmethod
    def migrate(db):
        columns = {row['name'] for row in db.execute('PRAGMA table_info(lookups)')}
        if 'location' not in columns:
            db.execute('ALTER TABLE lookups ADD COLUMN location TEXT')
        db.execute('CREATE INDEX IF NOT EXISTS lookup_dimensions '
                   'ON lookups(experiment, arm, outcome_epoch, scope, location)')

    def connect(self):
        db = sqlite3.connect(self.filename, timeout=6, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    @contextmanager
    def transaction(self, *, change=False):
        with closing(self.connect()) as db:
            db.execute('BEGIN IMMEDIATE' if change else 'BEGIN')
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    @staticmethod
    def head(db):
        return db.execute('SELECT revision FROM heads WHERE id=1').fetchone()[0]

    @staticmethod
    def read_profiles(db, release):
        return {row['stage']: (row['revision'], row['digest'], json.loads(row['rows']))
                for row in db.execute('''SELECT b.stage, p.revision, p.digest, p.rows
                                         FROM bindings b JOIN profiles p
                                           ON p.stage=b.stage AND p.revision=b.profile
                                         WHERE b.release=?''', (release,))}

    @staticmethod
    def find_refs(db, stage, profile, renewal_terms):
        if not renewal_terms:
            return set()
        markers = ','.join('?' for _ in renewal_terms)
        return {row['ref'] for row in db.execute(
            f'SELECT DISTINCT ref FROM postings WHERE stage=? AND profile=? AND token IN ({markers})',
            (stage, profile, *renewal_terms))}

    @staticmethod
    def withdrawal_refs(db):
        return {row['ref'] for row in db.execute('SELECT ref FROM withdrawals WHERE blocked=1')}

    @staticmethod
    def load_replay(db, command_id, digest):
        row = db.execute('SELECT digest, receipt FROM commands WHERE command_id=?', (command_id,)).fetchone()
        if row is None:
            return None
        if row['digest'] != digest:
            raise ContractError('command_conflict', command_id)
        return json.loads(row['receipt'])

    @staticmethod
    def build_profile(db, stage, revision, before, rows, index):
        fingerprint = checksum(rows)
        db.execute('INSERT INTO profiles VALUES (?,?,?,?)', (stage, revision, fingerprint, encode(rows)))
        if index is None:
            return fingerprint
        old_profile, prior_rows = before
        previous = {row['ref']: row for row in prior_rows}
        updated = {row['ref']: row for row in rows}
        removed = {ref for ref in previous if previous[ref] != updated.get(ref)}
        insertion = [row for ref, row in updated.items() if row != previous.get(ref)]
        if old_profile:
            db.execute('''INSERT INTO postings SELECT stage, ?, token, ref FROM postings
                          WHERE stage=? AND profile=?''', (revision, stage, old_profile))
            db.executemany('DELETE FROM postings WHERE stage=? AND profile=? AND ref=?',
                           ((stage, revision, ref) for ref in sorted(removed)))
        db.executemany('INSERT INTO postings VALUES (?,?,?,?)',
                       ((stage, revision, token, ref) for ref, token in index(insertion)))
        return fingerprint

    @staticmethod
    def commit_release(db, revision, previous_filing, base, reason, bindings, withdrawals):
        created = int(time.time())
        db.execute('INSERT INTO releases VALUES (?,?,?,?,?)', (revision, previous_filing, base, reason, created))
        db.executemany('INSERT INTO bindings VALUES (?,?,?)',
                       ((revision, stage, profile) for stage, profile in bindings.items()))
        db.executemany('''INSERT INTO withdrawals VALUES (?,?,?)
                          ON CONFLICT(ref) DO UPDATE SET blocked=excluded.blocked, revision=excluded.revision''',
                       ((ref, blocked, revision) for ref, blocked in withdrawals.items()))
        db.execute('UPDATE heads SET revision=? WHERE id=1', (revision,))

    @staticmethod
    def remembered(db, demand):
        if not demand.thread:
            return {}
        row = db.execute('''SELECT clue, scope, search_at FROM lookups
                            WHERE actor=? AND thread=? AND scope=? AND search_at <= ?
                            ORDER BY search_at DESC, id DESC LIMIT 1''',
                         (demand.actor, demand.thread, demand.scope, demand.at)).fetchone()
        return dict(row) if row else {}

    @staticmethod
    def measured(db, at):
        measurements = db.execute('''SELECT l.experiment,l.arm,l.outcome_epoch,count(*) AS measured,
                 sum(1-f.success) AS faults, sum(f.elapsed) AS elapsed FROM feedback f
                 JOIN lookups l ON l.id=f.exposure WHERE f.recorded<=? AND f.recorded>?-86400
                 GROUP BY l.experiment,l.arm,l.outcome_epoch''', (at, at))
        board = {(r['experiment'], r['arm'], r['outcome_epoch']): dict(r) for r in measurements}
        # Dimensioned receipts: business domain (scope) and district (location_code).
        # The legacy 3-tuple stays the pooled view; enriched keys let a domain or
        # district keep its own congestion instead of inheriting neighbours'.
        dimensions = db.execute('''SELECT l.experiment,l.arm,l.outcome_epoch,l.scope,l.location,
                 count(*) AS measured, sum(1-f.success) AS faults, sum(f.elapsed) AS elapsed
                 FROM feedback f JOIN lookups l ON l.id=f.exposure
                 WHERE f.recorded<=? AND f.recorded>?-86400
                 GROUP BY l.experiment,l.arm,l.outcome_epoch,l.scope,l.location''', (at, at))

        def add_aggregate(target, key, row):
            slot = target.get(key)
            piece = {'measured': row['measured'] or 0, 'faults': row['faults'] or 0,
                     'elapsed': row['elapsed'] or 0}
            if slot is None:
                target[key] = piece
            else:
                slot['measured'] += piece['measured']
                slot['faults'] += piece['faults']
                slot['elapsed'] += piece['elapsed']

        for row in dimensions:
            watched = (row['experiment'], row['arm'], row['outcome_epoch'])
            # Domain slice (aggregated across the domain's districts) as a 4-tuple and
            # the district slice as a 5-tuple. District-only cross-domain aggregation is
            # derived by the saturation board from the 5-tuples, so 4-tuples keep their
            # unambiguous "business domain" meaning.
            add_aggregate(board, (*watched, row['scope']), row)
            if row['location']:
                add_aggregate(board, (*watched, row['scope'], row['location']), row)
        return board

    @staticmethod
    def record_lookup(db, demand, revision, clue, results, allocation):
        experiment, arm, epoch = allocation or (None, None, None)
        cursor = db.execute('''INSERT INTO lookups(actor, revision, thread, clue, scope, location, search_at, count,
                                                   experiment, arm, outcome_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                            (demand.actor, revision, demand.thread, clue if demand.thread else None, demand.scope,
                             getattr(demand, 'location', None), demand.at, results, experiment, arm, epoch))
        return cursor.lastrowid

    @staticmethod
    def record_feedback(db, exposure, actor, event, ok, duration, recorded):
        owner = db.execute('SELECT actor, experiment, arm, search_at FROM lookups WHERE id=?', (exposure,)).fetchone()
        if owner is None or owner['actor'] != actor or not owner['experiment']:
            raise ContractError('unknown_exposure', 'no eligible allocation for this actor')
        if not owner['search_at'] <= recorded < owner['search_at'] + 86400:
            raise ContractError('feedback_window', 'observations must arrive within the exposure day')
        existing = db.execute('SELECT event, success, elapsed, recorded FROM feedback WHERE exposure=?',
                              (exposure,)).fetchone()
        value = (event, ok, duration, recorded)
        if existing:
            if tuple(existing) != value:
                raise ContractError('feedback_conflict', 'an exposure already has an outcome')
            return {'exposure': exposure, 'status': 'replayed'}
        db.execute('INSERT INTO feedback VALUES (?,?,?,?,?)', (exposure, *value))
        return {'exposure': exposure, 'status': 'recorded'}
