import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .models import Track


DEFAULT_SETTINGS = {'quality': 'flac_mp3', 'min_bitrate': 320, 'duration_tolerance': 5,
                    'search_seconds': 15, 'search_workers': 2, 'max_inflight': 40,
                    'auto_download': False, 'queue_running': False}


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS playlists (
                    id INTEGER PRIMARY KEY, source_key TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
                    source TEXT NOT NULL, imported_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS tracks (
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL, artists TEXT NOT NULL,
                    album TEXT NOT NULL, duration_ms INTEGER NOT NULL, spotify_id TEXT NOT NULL,
                    isrc TEXT NOT NULL, metadata_key TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ready',
                    candidates TEXT NOT NULL DEFAULT '[]', selected TEXT, batch_id TEXT, search_id TEXT,
                    progress REAL NOT NULL DEFAULT 0, error TEXT, local_path TEXT,
                    updated_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS tracks_metadata ON tracks(metadata_key);
                CREATE INDEX IF NOT EXISTS tracks_status ON tracks(status, id);
                CREATE TABLE IF NOT EXISTS identities (
                    kind TEXT NOT NULL, value TEXT NOT NULL, track_id INTEGER REFERENCES tracks(id),
                    PRIMARY KEY(kind, value));
                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    playlist_id INTEGER REFERENCES playlists(id), track_id INTEGER REFERENCES tracks(id),
                    position INTEGER NOT NULL, PRIMARY KEY(playlist_id, track_id));
                CREATE TABLE IF NOT EXISTS local_files (
                    path TEXT PRIMARY KEY, metadata_key TEXT NOT NULL, isrc TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL, mtime REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS local_metadata ON local_files(metadata_key);
            ''')

    def recover_interrupted_searches(self):
        with self.connect() as db:
            db.execute("UPDATE tracks SET status='pending' WHERE status='searching'")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def settings(self) -> dict:
        with self.connect() as db:
            return DEFAULT_SETTINGS | {r['key']: json.loads(r['value']) for r in db.execute('SELECT * FROM settings')}

    def set_settings(self, values: dict):
        with self.connect() as db:
            db.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)', [(k, json.dumps(v)) for k, v in values.items()])

    @staticmethod
    def local_match(db, track: Track):
        if track.isrc:
            row = db.execute('SELECT * FROM local_files WHERE isrc=?', (track.isrc.upper(),)).fetchone()
            if row and Path(row['path']).is_file():
                return row['path']
        if track.duration_ms:
            for row in db.execute('SELECT * FROM local_files WHERE metadata_key=? AND ABS(duration_ms-?)<=2000', (track.metadata_key, track.duration_ms)):
                if Path(row['path']).is_file() and not (track.isrc and row['isrc'] and track.isrc.upper() != row['isrc']):
                    return row['path']

    def import_playlist(self, name: str, source_key: str, source: str, tracks: list[Track], skipped=0) -> dict:
        new, duplicates = 0, 0
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO playlists(source_key,name,source,imported_at) VALUES (?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET name=excluded.name, imported_at=excluded.imported_at', (source_key, name, source, time.time()))
            playlist_id = db.execute('SELECT id FROM playlists WHERE source_key=?', (source_key,)).fetchone()[0]
            db.execute('DELETE FROM playlist_tracks WHERE playlist_id=?', (playlist_id,))
            for position, track in enumerate(tracks):
                existing = None
                for kind, value in track.identities():
                    existing = db.execute('SELECT t.* FROM identities i JOIN tracks t ON t.id=i.track_id WHERE i.kind=? AND i.value=?', (kind, value)).fetchone()
                    if existing:
                        break
                if not existing:
                    for row in db.execute('SELECT * FROM tracks WHERE metadata_key=?', (track.metadata_key,)):
                        # A missing duration is too ambiguous for metadata-only deduplication.
                        compatible_isrc = not (track.isrc and row['isrc'] and track.isrc.upper() != row['isrc'].upper())
                        if compatible_isrc and track.duration_ms and row['duration_ms'] and abs(row['duration_ms'] - track.duration_ms) <= 2000:
                            existing = row
                            break
                if existing:
                    track_id = existing['id']
                    duplicates += 1
                    db.execute("UPDATE tracks SET spotify_id=CASE WHEN spotify_id='' THEN ? ELSE spotify_id END, isrc=CASE WHEN isrc='' THEN ? ELSE isrc END WHERE id=?", (track.spotify_id, track.isrc.upper(), track_id))
                else:
                    path = self.local_match(db, track)
                    cursor = db.execute('INSERT INTO tracks(title,artist,artists,album,duration_ms,spotify_id,isrc,metadata_key,status,local_path,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                        (track.title, track.artist, json.dumps(track.artists), track.album, track.duration_ms, track.spotify_id, track.isrc.upper(), track.metadata_key, 'downloaded' if path else 'ready', path, time.time()))
                    track_id = cursor.lastrowid
                    new += 1
                for kind, value in track.identities():
                    db.execute('INSERT OR IGNORE INTO identities VALUES (?,?,?)', (kind, value, track_id))
                db.execute('INSERT OR IGNORE INTO playlist_tracks VALUES (?,?,?)', (playlist_id, track_id, position))
        return {'playlist_id': playlist_id, 'name': name, 'new': new, 'duplicates': duplicates, 'skipped': skipped}

    @staticmethod
    def decode(row):
        if row is None:
            return None
        result = dict(row)
        for key in ('artists', 'candidates', 'selected'):
            if key in result:
                result[key] = json.loads(result[key]) if result[key] else None
        return result

    def get_track(self, track_id):
        with self.connect() as db:
            return self.decode(db.execute('SELECT * FROM tracks WHERE id=?', (track_id,)).fetchone())

    def update(self, track_id, **values):
        allowed = {'status', 'candidates', 'selected', 'batch_id', 'search_id', 'progress', 'error', 'local_path'}
        if not values or not values.keys() <= allowed:
            raise ValueError('Invalid track update')
        for key in ('candidates', 'selected'):
            if key in values:
                values[key] = json.dumps(values[key]) if values[key] is not None else None
        values['updated_at'] = time.time()
        with self.connect() as db:
            db.execute('UPDATE tracks SET ' + ','.join(k+'=?' for k in values) + ' WHERE id=?', (*values.values(), track_id))

    def claim(self, track_id, from_statuses, to_status) -> bool:
        with self.connect() as db:
            return db.execute('UPDATE tracks SET status=?,updated_at=? WHERE id=? AND status IN (' + ','.join('?' for _ in from_statuses) + ')', (to_status, time.time(), track_id, *from_statuses)).rowcount == 1

    def claim_next(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM tracks WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE tracks SET status='searching',error=NULL,updated_at=? WHERE id=?", (time.time(), row['id']))
            return self.decode(row)

    def queue(self, playlist_id=None, retry=False, track_ids=None):
        statuses = ('ready', 'not_found', 'failed') if retry else ('ready',)
        if track_ids is not None:
            if not track_ids:
                return 0
            if retry:
                statuses += ('skipped',)
        with self.connect() as db:
            condition = 'status IN (' + ','.join('?' for _ in statuses) + ')'
            args = list(statuses)
            if playlist_id is not None:
                condition += ' AND id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id=?)'
                args.append(playlist_id)
            if track_ids is not None:
                condition += ' AND id IN (SELECT value FROM json_each(?))'
                args.append(json.dumps(track_ids))
            count = db.execute("UPDATE tracks SET status='pending',error=NULL,batch_id=NULL,selected=NULL,progress=0,updated_at=? WHERE " + condition, (time.time(), *args)).rowcount
        self.set_settings({'queue_running': True})
        return count

    def artists(self, playlist_id=None):
        condition, args = '1=1', []
        if playlist_id is not None:
            condition = 't.id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id=?)'
            args.append(playlist_id)
        with self.connect() as db:
            return [dict(row) for row in db.execute('''SELECT a.value AS name, COUNT(DISTINCT t.id) AS track_count
                FROM tracks t, json_each(t.artists) a WHERE ''' + condition + '''
                GROUP BY a.value ORDER BY a.value COLLATE NOCASE''', args)]

    def selected_tracks(self, track_ids=(), artists=(), playlist_id=None):
        if not track_ids and not artists:
            return []
        condition = '''(t.id IN (SELECT value FROM json_each(?)) OR EXISTS
            (SELECT 1 FROM json_each(t.artists) a WHERE a.value IN (SELECT value FROM json_each(?))))'''
        args = [json.dumps(list(track_ids)), json.dumps(list(artists))]
        if playlist_id is not None:
            condition += ' AND t.id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id=?)'
            args.append(playlist_id)
        with self.connect() as db:
            return [self.decode(row) for row in db.execute('SELECT t.* FROM tracks t WHERE '+condition+' ORDER BY t.id', args)]

    def active(self):
        with self.connect() as db:
            return [self.decode(r) for r in db.execute("SELECT * FROM tracks WHERE status IN ('submitting','queued','downloading')")]

    def library(self, playlist_id=None, status=None, query='', limit=100, offset=0):
        conditions, args = ['1=1'], []
        if playlist_id is not None:
            conditions.append('id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id=?)')
            args.append(playlist_id)
        if status:
            conditions.append('status=?')
            args.append(status)
        if query:
            conditions.append('(title LIKE ? OR artist LIKE ?)')
            args.extend(['%'+query+'%'] * 2)
        where = ' AND '.join(conditions)
        with self.connect() as db:
            total = db.execute('SELECT COUNT(*) FROM tracks WHERE '+where, args).fetchone()[0]
            rows = db.execute('SELECT * FROM tracks WHERE '+where+' ORDER BY id LIMIT ? OFFSET ?', (*args, limit, offset))
            return {'items': [self.decode(r) for r in rows], 'total': total}

    def summary(self):
        with self.connect() as db:
            counts = {r['status']: r['count'] for r in db.execute('SELECT status,COUNT(*) count FROM tracks GROUP BY status')}
            playlists = [dict(r) for r in db.execute('''SELECT p.*,COUNT(pt.track_id) track_count,
                SUM(CASE WHEN t.status='downloaded' THEN 1 ELSE 0 END) downloaded
                FROM playlists p LEFT JOIN playlist_tracks pt ON p.id=pt.playlist_id
                LEFT JOIN tracks t ON t.id=pt.track_id GROUP BY p.id ORDER BY p.imported_at DESC''')]
            memberships = db.execute('SELECT COUNT(*) FROM playlist_tracks').fetchone()[0]
        return {'counts': counts, 'playlists': playlists, 'total': sum(counts.values()),
                'duplicates_saved': max(0, memberships - sum(counts.values()))}
