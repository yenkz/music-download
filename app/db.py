import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from .matching import MATCH_SETTINGS, approved_sources, assess_candidates, matching_preferences
from .models import Track, TrackScope, genre_tags, normalize
from .slskd import DOWNLOAD_INTERRUPTED, REMOTE_ENQUEUE_TIMEOUT


DEFAULT_SETTINGS = {'quality': 'flac_mp3', 'min_bitrate': 320, 'duration_tolerance': 5,
                    'search_seconds': 15, 'search_workers': 2, 'fast_search': False,
                    'max_inflight': 40, 'peer_slot_target': 0,
                    'auto_download': False, 'queue_running': False, 'queue_paused': False}
ACTIVE_TRANSFERS = "('submitting','queued','downloading')"
TRACKED_TRANSFERS = "('submitting','queued','downloading','held')"
NO_FALLBACK_WARNING = 'No strong fallback was found.'
FILTERED_SAVED_RESULTS = 'No saved files meet the current matching rules. Search again to check other files.'
COLLECTION_FILTERS = {'downloaded': 'verified', 'finalizing': 'finalizing', 'missing': 'missing', 'unavailable': 'unavailable'}
BULK_ATTENTION = '''(error IS NOT NULL OR bulk_warning IS NOT NULL OR status IN ('not_found','failed','held','skipped')
    OR (status='downloaded' AND collection_state IN ('missing','unavailable'))
    OR (status='review' AND (bulk_best IS NULL OR bulk_fallback IS NULL)))'''
COMPACT_TRACK_FIELDS = ('id', 'title', 'artist', 'album', 'duration_ms', 'release_year', 'genres', 'bpm',
                        'status', 'progress', 'error', 'bulk_warning', 'local_path', 'interactive', 'collection_state')
LIBRARY_REVISION_FIELDS = {
    'tracks': COMPACT_TRACK_FIELDS + ('artists', 'bulk_batch_id', 'bulk_search'),
    'playlist_tracks': ('playlist_id', 'track_id'),
    'bulk_batches': ('id', 'confirmed_count', 'approve_remaining'),
}
normalize_facet = lru_cache(maxsize=4096)(normalize)


def matches_library_query(text, terms):
    normalized = normalize(text)
    return all(term in normalized for term in terms.split())


def track_conditions(scope):
    conditions, args = ['1=1'], []
    if scope.playlist_id is not None:
        conditions.append('t.id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id=?)')
        args.append(scope.playlist_id)
    if scope.status in COLLECTION_FILTERS:
        conditions.append("t.status='downloaded' AND COALESCE(t.collection_state,'finalizing')=?")
        args.append(COLLECTION_FILTERS[scope.status])
    elif scope.status:
        conditions.append('t.status=?')
        args.append(scope.status)
    if query := scope.query.strip():
        text = "(t.artist || ' ' || t.title || ' ' || t.album)"
        if terms := normalize(query):
            conditions.append(f'matches_library_query({text}, ?)')
            args.append(terms)
        else:
            conditions.append(f'instr(casefold_text({text}), ?) > 0')
            args.append(query.casefold())
    for field in ('title', 'album'):
        if term := getattr(scope, field).strip().casefold():
            conditions.append(f'instr(casefold_text(t.{field}), ?) > 0')
            args.append(term)
    artists = [key for name in scope.artist.split(';') if (key := normalize(name))]
    if artists:
        conditions.append('EXISTS (SELECT 1 FROM json_each(t.artists) WHERE normalize_text(value) IN (SELECT value FROM json_each(?)))')
        args.append(json.dumps(artists))
    if scope.duration_from is not None or scope.duration_to is not None:
        conditions.append('t.duration_ms > 0')
        # Match the rounded seconds shown in the track table.
        if scope.duration_from is not None:
            conditions.append('t.duration_ms >= ?')
            args.append(scope.duration_from * 1000 - 500)
        if scope.duration_to is not None:
            conditions.append('t.duration_ms < ?')
            args.append(scope.duration_to * 1000 + 500)
    for field, lower, upper in (('release_year', scope.year_from, scope.year_to), ('bpm', scope.bpm_from, scope.bpm_to)):
        bounds = []
        for operator, bound in (('>=', lower), ('<=', upper)):
            if bound is not None:
                bounds.append(f't.{field}{operator}?')
                args.append(bound)
        if bounds:
            keep_missing = scope.include_unknown or (field == 'bpm' and scope.keep_unknown_bpm)
            missing = f' OR t.{field} IS NULL' if keep_missing else ''
            conditions.append('('+' AND '.join(bounds)+missing+')')
    included, excluded = genre_tags(scope.genre), genre_tags(scope.exclude_genre)
    if included or excluded:
        matches = '''EXISTS (SELECT 1 FROM json_each(t.genres) g, json_each(?) term
            WHERE instr(' ' || normalize_text(g.value) || ' ', ' ' || term.value || ' ') > 0)'''
        tagged = []
        if included:
            tagged.append(matches)
            args.append(json.dumps([normalize(genre) for genre in included]))
        if excluded:
            tagged.extend(('json_array_length(t.genres)>0', 'NOT '+matches))
            args.append(json.dumps([normalize(genre) for genre in excluded]))
        keep_missing = scope.include_unknown or (scope.keep_unknown_genre and not included)
        missing = ' OR json_array_length(t.genres)=0' if keep_missing else ''
        conditions.append('('+' AND '.join(tagged)+missing+')')
    return ' AND '.join(conditions), args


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
                CREATE TABLE IF NOT EXISTS genre_jobs (
                    playlist_id INTEGER PRIMARY KEY REFERENCES playlists(id) ON DELETE CASCADE,
                    revision INTEGER NOT NULL, phase TEXT NOT NULL, updated INTEGER NOT NULL DEFAULT 0,
                    warning TEXT);
                CREATE TABLE IF NOT EXISTS local_files (
                    path TEXT PRIMARY KEY, metadata_key TEXT NOT NULL, isrc TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL, mtime REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS local_metadata ON local_files(metadata_key);
                CREATE INDEX IF NOT EXISTS local_isrc ON local_files(isrc);
                CREATE TABLE IF NOT EXISTS bulk_batches (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL, confirmed_count INTEGER);
            ''')
            db.execute('BEGIN IMMEDIATE')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(tracks)')}
            additions = {'release_year': 'INTEGER', 'genres': "TEXT NOT NULL DEFAULT '[]'", 'bpm': 'REAL',
                         'review_only': 'INTEGER NOT NULL DEFAULT 0', 'bulk_batch_id': 'INTEGER REFERENCES bulk_batches(id)',
                         'bulk_best': 'TEXT', 'bulk_fallback': 'TEXT', 'bulk_warning': 'TEXT',
                         'bulk_search': 'INTEGER NOT NULL DEFAULT 0', 'download_transfer_id': 'TEXT',
                         'interactive': 'INTEGER NOT NULL DEFAULT 0', 'hold_reason': 'TEXT',
                         'active_transfer_id': 'TEXT', 'submission_replays': 'INTEGER NOT NULL DEFAULT 0',
                         'submission_size': 'INTEGER NOT NULL DEFAULT 0',
                         'stage_started_at': 'REAL', 'approved_at': 'REAL', 'first_byte_at': 'REAL',
                         'search_query': 'TEXT', 'search_rejections': 'TEXT', 'saved_candidates': 'TEXT',
                         'collection_state': 'TEXT'}
            for name, definition in additions.items():
                if name not in columns:
                    db.execute(f'ALTER TABLE tracks ADD COLUMN {name} {definition}')
            db.execute('CREATE INDEX IF NOT EXISTS tracks_bulk ON tracks(bulk_batch_id, id)')
            db.execute('CREATE INDEX IF NOT EXISTS tracks_queue_priority ON tracks(status, interactive, id)')
            # Progress and metadata writes can change updated_at within a stage.
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS track_stage_changed AFTER UPDATE OF status ON tracks
                WHEN OLD.status != NEW.status BEGIN
                    UPDATE tracks SET stage_started_at=(julianday('now') - 2440587.5) * 86400,
                        approved_at=CASE WHEN NEW.status='approved' AND OLD.status NOT IN {TRACKED_TRANSFERS}
                            THEN NEW.updated_at ELSE OLD.approved_at END,
                        first_byte_at=CASE WHEN NEW.status='approved' AND OLD.status NOT IN {TRACKED_TRANSFERS}
                            THEN NULL ELSE OLD.first_byte_at END
                    WHERE id=NEW.id;
                END''')
            bulk_columns = {row['name'] for row in db.execute('PRAGMA table_info(bulk_batches)')}
            if 'approve_remaining' not in bulk_columns:
                db.execute('ALTER TABLE bulk_batches ADD COLUMN approve_remaining INTEGER NOT NULL DEFAULT 0')
                db.execute('''UPDATE tracks SET bulk_search=1 WHERE status IN ('pending','searching') AND bulk_batch_id IN
                    (SELECT id FROM bulk_batches WHERE confirmed_count IS NULL)''')
            if 'hold_reason' not in columns:
                # Preserve outstanding daemon identities when upgrading an existing queue.
                db.execute('''UPDATE tracks SET status='held', hold_reason=CASE WHEN error=? THEN 'interrupted'
                    ELSE 'enqueue_timeout' END WHERE status='failed' AND batch_id IS NOT NULL AND
                    (error=? OR error LIKE ?)''', (DOWNLOAD_INTERRUPTED, DOWNLOAD_INTERRUPTED, f'%{REMOTE_ENQUEUE_TIMEOUT}%'))
                db.execute('''UPDATE tracks SET status='held', hold_reason='conflict'
                    WHERE status IN ('submitting','queued','downloading') AND batch_id IS NOT NULL
                    AND error LIKE 'This file is already transferring in slskd.%' ''')
                db.execute('''UPDATE tracks SET status='held', hold_reason='missing'
                    WHERE status='submitting' AND batch_id IS NOT NULL
                    AND error LIKE 'Batch exists in slskd but this file has no transfer%' ''')
                db.execute('''INSERT OR IGNORE INTO settings SELECT 'queue_paused','true'
                    WHERE EXISTS (SELECT 1 FROM settings WHERE key='queue_running' AND value='false')''')
            if 'search_rejections' not in columns:
                self.refresh_reviews(db, self.read_settings(db))
            self.init_library_revision(db)

    @staticmethod
    def init_library_revision(db):
        db.execute('''CREATE TABLE IF NOT EXISTS library_revision (
            id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL)''')
        db.execute('INSERT OR IGNORE INTO library_revision VALUES (1, lower(hex(randomblob(16))))')
        bump = 'UPDATE library_revision SET revision=lower(hex(randomblob(16))) WHERE id=1;'
        # Track the fields used by compact pages, their counts and bulk eligibility.
        for table, fields in LIBRARY_REVISION_FIELDS.items():
            changed = ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in fields)
            for event in ('INSERT', 'UPDATE', 'DELETE'):
                clause = f'{event} ON {table}'
                if event == 'UPDATE':
                    clause = f'UPDATE OF {", ".join(fields)} ON {table} WHEN {changed}'
                db.execute(f'''CREATE TRIGGER IF NOT EXISTS library_revision_{table}_{event.lower()}
                    AFTER {clause} BEGIN {bump} END''')

    @staticmethod
    def read_library_revision(db):
        return db.execute('SELECT revision FROM library_revision WHERE id=1').fetchone()[0]

    def recover_interrupted_searches(self, track_id=None):
        with self.connect() as db:
            db.execute("UPDATE tracks SET status='pending' WHERE status='searching' AND (? IS NULL OR id=?)",
                (track_id, track_id))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.create_function('normalize_text', 1, normalize_facet, deterministic=True)
        db.create_function('casefold_text', 1, str.casefold, deterministic=True)
        db.create_function('matches_library_query', 2, matches_library_query, deterministic=True)
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def settings(self) -> dict:
        with self.connect() as db:
            return self.read_settings(db)

    @staticmethod
    def read_settings(db):
        return DEFAULT_SETTINGS | {r['key']: json.loads(r['value']) for r in db.execute('SELECT * FROM settings')}

    def set_settings(self, values: dict):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = self.read_settings(db) if any(key in values for key in MATCH_SETTINGS) else None
            db.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)', [(k, json.dumps(v)) for k, v in values.items()])
            if previous and matching_preferences(previous) != matching_preferences(previous | values):
                self.refresh_reviews(db, previous | values)

    def refresh_reviews(self, db, settings, track_id=None):
        rows = db.execute('''SELECT id,title,artists,duration_ms,candidates,saved_candidates,error FROM tracks
            WHERE (status='review' OR (status='not_found' AND saved_candidates IS NOT NULL))
            AND (? IS NULL OR id=?)''', (track_id, track_id)).fetchall()
        for row in rows:
            saved = json.loads(row['saved_candidates'] or row['candidates'])
            if not saved:
                continue
            track = dict(row) | {'artists': json.loads(row['artists'])}
            candidates, _ = assess_candidates(track, saved, settings)
            best, fallback = approved_sources(candidates)
            error = row['error'] if row['error'] != FILTERED_SAVED_RESULTS else None
            db.execute('''UPDATE tracks SET status=?, candidates=?, saved_candidates=?, bulk_best=?,
                bulk_fallback=?, error=?, updated_at=? WHERE id=?''',
                ('review' if candidates else 'not_found', json.dumps(candidates), json.dumps(saved),
                 json.dumps(best) if best else None, json.dumps(fallback) if fallback else None,
                 error if candidates else FILTERED_SAVED_RESULTS, time.time(), row['id']))

    @staticmethod
    def resume_queue(db):
        db.execute('''INSERT OR REPLACE INTO settings SELECT 'queue_running','true'
            WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key='queue_paused' AND value='true')''')

    @staticmethod
    def local_match(db, track: Track):
        if track.isrc:
            for row in db.execute('SELECT path FROM local_files WHERE isrc=?', (track.isrc.upper(),)):
                if Database.indexed_file_exists(row['path']):
                    return row['path']
        if track.duration_ms:
            for row in db.execute('SELECT * FROM local_files WHERE metadata_key=? AND ABS(duration_ms-?)<=2000', (track.metadata_key, track.duration_ms)):
                if not (track.isrc and row['isrc'] and track.isrc.upper() != row['isrc']) and Database.indexed_file_exists(row['path']):
                    return row['path']

    @staticmethod
    def indexed_file_exists(path):
        try:
            return Path(path).is_file()
        except OSError:
            return False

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
                    genres = genre_tags(json.loads(existing['genres']) + track.genres)
                    db.execute('''UPDATE tracks SET spotify_id=CASE WHEN spotify_id='' THEN ? ELSE spotify_id END,
                        isrc=CASE WHEN isrc='' THEN ? ELSE isrc END,
                        duration_ms=CASE WHEN duration_ms=0 THEN ? ELSE duration_ms END,
                        release_year=COALESCE(release_year, ?), genres=?, bpm=COALESCE(bpm, ?) WHERE id=?''',
                        (track.spotify_id, track.isrc.upper(), track.duration_ms, track.release_year, json.dumps(genres), track.bpm, track_id))
                    if not existing['duration_ms'] and track.duration_ms:
                        self.refresh_reviews(db, self.read_settings(db), track_id)
                else:
                    path = self.local_match(db, track)
                    cursor = db.execute('''INSERT INTO tracks(title,artist,artists,album,duration_ms,spotify_id,isrc,metadata_key,status,
                        local_path,updated_at,release_year,genres,bpm,collection_state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (track.title, track.artist, json.dumps(track.artists), track.album, track.duration_ms, track.spotify_id,
                         track.isrc.upper(), track.metadata_key, 'downloaded' if path else 'ready', path, time.time(),
                         track.release_year, json.dumps(track.genres), track.bpm, 'verified' if path else None))
                    track_id = cursor.lastrowid
                    new += 1
                for kind, value in track.identities():
                    db.execute('INSERT OR IGNORE INTO identities VALUES (?,?,?)', (kind, value, track_id))
                db.execute('INSERT OR IGNORE INTO playlist_tracks VALUES (?,?,?)', (playlist_id, track_id, position))
            db.execute("""INSERT INTO genre_jobs(playlist_id,revision,phase) VALUES (?,1,'queued')
                ON CONFLICT(playlist_id) DO UPDATE SET
                    revision=revision+1, phase='queued', updated=0, warning=NULL""", (playlist_id,))
            missing_duration = db.execute('''SELECT COUNT(*) FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id
                WHERE pt.playlist_id=? AND t.duration_ms=0''', (playlist_id,)).fetchone()[0]
        return {'playlist_id': playlist_id, 'name': name, 'new': new, 'duplicates': duplicates, 'skipped': skipped,
                'missing_duration': missing_duration}

    def recover_genre_jobs(self):
        with self.connect() as db:
            db.execute("UPDATE genre_jobs SET phase='queued' WHERE phase='running'")

    def claim_genre_job(self):
        with self.connect() as db:
            job = db.execute("""UPDATE genre_jobs SET phase='running'
                WHERE playlist_id=(SELECT j.playlist_id FROM genre_jobs j JOIN playlists p ON p.id=j.playlist_id
                    WHERE j.phase='queued' ORDER BY p.imported_at, j.playlist_id LIMIT 1)
                RETURNING playlist_id, revision""").fetchone()
            return (job['playlist_id'], job['revision']) if job else None

    def genre_jobs(self):
        with self.connect() as db:
            return {row['playlist_id']: dict(row) for row in db.execute(
                'SELECT playlist_id, phase, updated, warning FROM genre_jobs')}

    def genre_job_tracks(self, playlist_id):
        with self.connect() as db:
            return [self.decode(row) for row in db.execute("""SELECT t.id,t.title,t.artists,t.album,t.release_year,
                t.duration_ms,t.spotify_id,t.isrc,t.genres,t.bpm FROM tracks t JOIN playlist_tracks pt ON t.id=pt.track_id
                WHERE pt.playlist_id=? ORDER BY pt.position,t.id""", (playlist_id,))]

    def save_genre_job(self, job, updates=(), *, phase='running', warning=None):
        playlist_id, revision = job
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute("""SELECT 1 FROM genre_jobs
                WHERE playlist_id=? AND revision=? AND phase='running'""", job).fetchone()
            if not current:
                return False
            changed = 0
            for track_id, tags, bpm in updates:
                track = db.execute("""SELECT t.id,t.genres,t.bpm,t.release_year FROM tracks t
                    JOIN playlist_tracks pt ON t.id=pt.track_id WHERE pt.playlist_id=? AND t.id=?""",
                    (playlist_id, track_id)).fetchone()
                if track:
                    changed += self.merge_metadata(db, track, tags, bpm)
            db.execute('UPDATE genre_jobs SET phase=?, warning=?, updated=updated+? WHERE playlist_id=?',
                       (phase, warning, changed, playlist_id))
            return True

    @staticmethod
    def merge_metadata(db, existing, tags, bpm=None, year=None):
        saved = json.loads(existing['genres'])
        genres = genre_tags(saved + tags)
        bpm = existing['bpm'] or bpm
        year = existing['release_year'] or year
        if (saved, existing['bpm'], existing['release_year']) == (genres, bpm, year):
            return False
        db.execute('UPDATE tracks SET genres=?, bpm=?, release_year=? WHERE id=?',
                   (json.dumps(genres), bpm, year, existing['id']))
        return True

    def enrich_spotify_tracks(self, tracks: list[Track], playlist_id=None):
        updated = set()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for track in tracks:
                existing = None
                for kind, value in track.identities():
                    existing = db.execute('''SELECT t.id,t.genres,t.bpm,t.release_year FROM identities i JOIN tracks t ON t.id=i.track_id
                        WHERE i.kind=? AND i.value=? AND (? IS NULL OR EXISTS (SELECT 1 FROM playlist_tracks pt
                            WHERE pt.playlist_id=? AND pt.track_id=t.id))''', (kind, value, playlist_id, playlist_id)).fetchone()
                    if existing:
                        break
                if existing and self.merge_metadata(db, existing, track.genres, track.bpm, track.release_year):
                    updated.add(existing['id'])
        return len(updated)

    @staticmethod
    def decode(row):
        if row is None:
            return None
        result = dict(row)
        result.pop('saved_candidates', None)
        if result.get('status') == 'downloaded' and result.get('collection_state') is None:
            result['collection_state'] = 'finalizing'
        for key in ('artists', 'candidates', 'selected', 'genres', 'bulk_best', 'bulk_fallback', 'search_rejections'):
            if key in result:
                result[key] = json.loads(result[key]) if result[key] else None
        return result

    def get_track(self, track_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM tracks WHERE id=?', (track_id,)).fetchone()
            track = self.decode(row)
            if track and track['status'] == 'review':
                track['candidate_revision'] = self.candidate_revision(row)
            return track

    @staticmethod
    def candidate_revision(row):
        return hashlib.sha256(json.dumps((row['id'], row['search_id'], row['updated_at'], row['candidates'])).encode()).hexdigest()

    def approve_candidate(self, track_id, index, revision):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM tracks WHERE id=? AND status='review'", (track_id,)).fetchone()
            if row is None:
                raise ValueError('This track is no longer awaiting review.')
            if revision != self.candidate_revision(row):
                raise ValueError('The file choices changed. Reopen review and select a file again.')
            candidates = json.loads(row['candidates']) or []
            if not 0 <= index < len(candidates):
                raise ValueError('Invalid candidate index.')
            # Only the selected file was approved. Bulk fallback needs its own confirmation.
            approved = db.execute('''UPDATE tracks SET status='approved', selected=?, interactive=1,
                batch_id=NULL, bulk_best=NULL, bulk_fallback=NULL, bulk_warning=NULL, bulk_search=0,
                hold_reason=NULL, active_transfer_id=NULL, error=NULL, progress=0, updated_at=?
                WHERE id=? RETURNING *''', (json.dumps(candidates[index]), time.time(), track_id)).fetchone()
            self.resume_queue(db)
            return self.decode(approved)

    def update(self, track_id, *, active_batch=None, **values):
        allowed = {'status', 'candidates', 'selected', 'batch_id', 'search_id', 'progress', 'error', 'local_path',
                   'bulk_best', 'bulk_fallback', 'bulk_warning', 'download_transfer_id', 'hold_reason', 'active_transfer_id',
                   'interactive', 'collection_state'}
        if not values or not values.keys() <= allowed:
            raise ValueError('Invalid track update')
        for key in ('candidates', 'selected', 'bulk_best', 'bulk_fallback'):
            if key in values:
                values[key] = json.dumps(values[key]) if values[key] is not None else None
        values['updated_at'] = time.time()
        condition, args = 'id=?', [track_id]
        if active_batch is not None:
            condition += f' AND batch_id=? AND status IN {TRACKED_TRANSFERS}'
            args.append(active_batch)
        with self.connect() as db:
            db.execute('UPDATE tracks SET ' + ','.join(k+'=?' for k in values) + ' WHERE '+condition, (*values.values(), *args))

    def claim(self, track_id, from_statuses, to_status) -> bool:
        with self.connect() as db:
            return db.execute('''UPDATE tracks SET status=?, updated_at=?,
                bulk_search=CASE ? WHEN 'skipped' THEN 0 WHEN 'pending' THEN EXISTS
                    (SELECT 1 FROM bulk_batches WHERE id=tracks.bulk_batch_id AND confirmed_count IS NULL) ELSE bulk_search END
                WHERE id=? AND status IN (''' + ','.join('?' for _ in from_statuses) + ')',
                (to_status, time.time(), to_status, track_id, *from_statuses)).rowcount == 1

    def request_search(self, track_id, query=None, *, replacement=False, previous_path=None):
        args = (query, time.time(), track_id)
        if replacement:
            eligible = "status='downloaded' AND collection_state='missing' AND local_path IS ?"
            args += (previous_path,)
        else:
            eligible = "(status IN ('ready','review','not_found','failed','skipped') OR (status='pending' AND interactive=0))"
        with self.connect() as db:
            count = db.execute('''UPDATE tracks SET status='pending', interactive=1, error=NULL, batch_id=NULL,
                selected=NULL, progress=0, bulk_best=NULL, bulk_fallback=NULL, bulk_warning=NULL, hold_reason=NULL,
                search_query=COALESCE(?, search_query), search_rejections=NULL, saved_candidates=NULL,
                local_path=NULL, collection_state=NULL, download_transfer_id=NULL,
                active_transfer_id=NULL, updated_at=?, bulk_search=CASE WHEN status='pending' THEN bulk_search ELSE
                    EXISTS (SELECT 1 FROM bulk_batches WHERE id=tracks.bulk_batch_id AND confirmed_count IS NULL) END
                WHERE id=? AND '''+eligible, args).rowcount
            if count:
                self.resume_queue(db)
            return bool(count)

    def claim_next(self, *, prefer_interactive=True):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            select = "SELECT * FROM tracks WHERE status='pending' AND interactive=? ORDER BY id LIMIT 1"
            row = db.execute(select, (prefer_interactive,)).fetchone() or db.execute(select, (not prefer_interactive,)).fetchone()
            if row:
                db.execute("UPDATE tracks SET status='searching',error=NULL,updated_at=? WHERE id=?", (time.time(), row['id']))
            return self.decode(row)

    def finish_search(self, track_id, *, status, candidates=(), search_id=None, error=None,
                      rejections=None, searched_with=None, searched_duration=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            track = db.execute('''SELECT t.*, b.approve_remaining
                FROM tracks t LEFT JOIN bulk_batches b ON b.id=t.bulk_batch_id WHERE t.id=? AND t.status='searching' ''',
                (track_id,)).fetchone()
            if track is None:
                return
            saved = None
            if candidates and searched_with is not None:
                settings = self.read_settings(db)
                if searched_with != matching_preferences(settings) or searched_duration != track['duration_ms']:
                    saved = json.dumps(candidates)
                    candidates, _ = assess_candidates(self.decode(track), candidates, settings)
                    if not candidates:
                        status, error = 'not_found', FILTERED_SAVED_RESULTS
            best, fallback = approved_sources(candidates)
            bulk_approved = bool(best and track['bulk_search'] and track['approve_remaining'])
            auto_approved = bool(best and status == 'review' and not track['review_only'] and
                db.execute("SELECT COUNT(*) FROM settings WHERE key IN ('auto_download','queue_running') AND value='true'").fetchone()[0] == 2)
            approved = bulk_approved or auto_approved
            individual = auto_approved and not bulk_approved
            best_json = json.dumps(best) if best else None
            db.execute('''UPDATE tracks SET status=?, candidates=?, search_id=?, error=?, bulk_search=0,
                search_rejections=?, saved_candidates=?,
                interactive=CASE WHEN ? THEN interactive ELSE 0 END,
                bulk_best=?, bulk_fallback=?, selected=?, bulk_warning=?, updated_at=? WHERE id=?''',
                ('approved' if approved else status, json.dumps(candidates), search_id, error,
                 json.dumps(rejections) if rejections is not None else None, saved, individual, None if individual else best_json,
                 json.dumps(fallback) if fallback and not individual else None, best_json if approved else None,
                 NO_FALLBACK_WARNING if bulk_approved and not fallback else None, time.time(), track_id))
            if bulk_approved:
                db.execute('UPDATE bulk_batches SET confirmed_count=confirmed_count+1 WHERE id=?', (track['bulk_batch_id'],))

    def queue(self, playlist_id=None, retry=False, track_ids=None, *, scope=None, review_only=False):
        statuses = ('ready', 'not_found', 'failed') if retry else ('ready',)
        if track_ids is not None:
            if not track_ids:
                return 0
            if retry:
                statuses += ('skipped',)
        condition, args = track_conditions(scope or TrackScope(playlist_id=playlist_id))
        condition += ' AND t.status IN (' + ','.join('?' for _ in statuses) + ')'
        args.extend(statuses)
        if track_ids is not None:
            condition += ' AND t.id IN (SELECT value FROM json_each(?))'
            args.append(json.dumps(track_ids))
        with self.connect() as db:
            count = db.execute('''UPDATE tracks AS t SET status='pending', error=NULL, batch_id=NULL, selected=NULL, progress=0,
                bulk_best=NULL, bulk_fallback=NULL, bulk_warning=NULL, hold_reason=NULL, active_transfer_id=NULL,
                interactive=0, updated_at=?, review_only=? OR EXISTS
                (SELECT 1 FROM bulk_batches WHERE id=t.bulk_batch_id AND confirmed_count IS NULL), bulk_search=EXISTS
                (SELECT 1 FROM bulk_batches WHERE id=t.bulk_batch_id AND confirmed_count IS NULL) WHERE '''+condition,
                (time.time(), review_only, *args)).rowcount
            if count:
                self.resume_queue(db)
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

    def transfer_tracks(self):
        with self.connect() as db:
            return [self.decode(row) for row in db.execute(f'''SELECT id, status, selected, batch_id, error, progress,
                hold_reason, active_transfer_id, bulk_best, bulk_fallback, submission_replays, submission_size, updated_at,
                approved_at, first_byte_at
                FROM tracks WHERE status IN {TRACKED_TRANSFERS}''')]

    def active_ids(self):
        with self.connect() as db:
            return {row['id'] for row in db.execute(f'SELECT id FROM tracks WHERE status IN {ACTIVE_TRANSFERS}')}

    def active_count(self):
        with self.connect() as db:
            return db.execute(f'SELECT COUNT(*) FROM tracks WHERE status IN {ACTIVE_TRANSFERS}').fetchone()[0]

    def active_peer_counts(self):
        with self.connect() as db:
            return dict(db.execute(f"""SELECT json_extract(selected,'$.username') AS peer, COUNT(*)
                FROM tracks WHERE status IN {ACTIVE_TRANSFERS} GROUP BY peer"""))

    def observe_first_byte(self, track):
        with self.connect() as db:
            db.execute(f'''UPDATE tracks SET first_byte_at=?
                WHERE id=? AND batch_id=? AND status IN {TRACKED_TRANSFERS} AND first_byte_at IS NULL''',
                (time.time(), track['id'], track['batch_id']))

    def hold_transfer(self, track, reason, message):
        with self.connect() as db:
            db.execute(f"""UPDATE tracks SET status='held', hold_reason=?, error=?
                WHERE id=? AND batch_id=? AND status IN {TRACKED_TRANSFERS}
                AND (status!='held' OR hold_reason IS NOT ? OR error IS NOT ?)""",
                (reason, message, track['id'], track['batch_id'], reason, message))

    def approval_group(self, limit, busy_peers, occupied_peers=(), *, prefer_interactive=True, saturated_peers=()):
        with self.connect() as db:
            rows = db.execute("""SELECT * FROM tracks WHERE status='approved'
                AND (json_extract(selected,'$.username'), interactive) = (
                    SELECT json_extract(selected,'$.username'), interactive FROM tracks WHERE status='approved'
                    AND json_extract(selected,'$.username') NOT IN (SELECT value FROM json_each(?))
                    ORDER BY (interactive=?) DESC, json_extract(selected,'$.username') IN (SELECT value FROM json_each(?)),
                        json_extract(selected,'$.username') IN (SELECT value FROM json_each(?)),
                        COALESCE(json_extract(selected,'$.free_slot'), 0) DESC, id LIMIT 1
                ) ORDER BY id LIMIT ?""",
                (json.dumps(list(busy_peers)), prefer_interactive, json.dumps(list(saturated_peers)),
                 json.dumps(list(occupied_peers)), limit))
            tracks, filenames = [], set()
            for row in rows:
                track = self.decode(row)
                filename = track['selected']['filename']
                if filename not in filenames:
                    tracks.append(track)
                    filenames.add(filename)
            return tracks

    def start_submissions(self, selections, batch_id, limit, *, replay=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute(f'SELECT COUNT(*) FROM tracks WHERE status IN {ACTIVE_TRANSFERS}').fetchone()[0]
            if active + len(selections) > limit:
                raise ValueError('The transfer queue is full. Wait for a download to finish.')
            started = []
            now = time.time()
            for track, candidate in selections:
                row = db.execute('''UPDATE tracks SET status='submitting', selected=?, batch_id=?, error=NULL, updated_at=?,
                    hold_reason=NULL, active_transfer_id=NULL, submission_size=?,
                    submission_replays=CASE WHEN ? THEN submission_replays+1 ELSE 0 END,
                    bulk_best=CASE WHEN status IN ('approved','held') THEN bulk_best END,
                    bulk_fallback=CASE WHEN status IN ('approved','held') THEN bulk_fallback END
                    WHERE id=? AND status=? AND updated_at=? RETURNING *''',
                    (json.dumps(candidate), batch_id, now, len(selections), replay,
                     track['id'], track['status'], track['updated_at'])).fetchone()
                if row is None:
                    raise ValueError('This track changed before it could be submitted.')
                started.append(self.decode(row))
            return started

    def filter_choices(self, kind, playlist_id=None, query=''):
        column = {'artist': 'artists', 'genre': 'genres'}[kind]
        where, args = track_conditions(TrackScope(playlist_id=playlist_id))
        term = normalize(query)
        with self.connect() as db:
            rows = db.execute(f'''SELECT MIN(tag.value) AS name, COUNT(DISTINCT t.id) AS track_count
                FROM tracks t, json_each(t.{column}) tag WHERE {where} AND (?='' OR instr(normalize_text(tag.value), ?) > 0)
                GROUP BY normalize_text(tag.value) ORDER BY track_count DESC, name COLLATE NOCASE LIMIT 20''', (*args, term, term))
            return [dict(row) for row in rows]

    def library(self, playlist_id=None, status=None, query='', limit=100, offset=0, *, scope=None, track_ids=None, compact=False):
        scope = scope or TrackScope(playlist_id=playlist_id, status=status, query=query)
        where, args = track_conditions(scope)
        fields = ', '.join(f't.{field}' for field in COMPACT_TRACK_FIELDS) if compact else 't.*'
        with self.connect() as db:
            db.execute('BEGIN')
            revision = self.read_library_revision(db) if compact else None
            eligible, eligible_args = self.bulk_eligibility(track_ids)
            total, downloadable = db.execute(f'''SELECT COUNT(*), COUNT(*) FILTER (WHERE {eligible})
                FROM tracks t WHERE {where}''', (*eligible_args, *args)).fetchone()
            rows = db.execute(f'SELECT {fields} FROM tracks t WHERE '+where+' ORDER BY t.id LIMIT ? OFFSET ?', (*args, limit, offset))
            items = [self.decode(r) for r in rows]
            if compact:
                for item in items:
                    path = item.pop('local_path')
                    item['local_filename'] = Path(path).name if path else None
            coverage_scope, coverage_args = track_conditions(TrackScope(playlist_id=scope.playlist_id))
            coverage = db.execute('''SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE json_array_length(genres)=0) AS genre,
                COUNT(*) FILTER (WHERE release_year IS NULL) AS year, COUNT(*) FILTER (WHERE bpm IS NULL) AS bpm
                FROM tracks t WHERE '''+coverage_scope, coverage_args).fetchone()
            page = {'items': items, 'total': total, 'missing_metadata': dict(coverage), 'downloadable': downloadable}
            if compact:
                page['tracks_revision'] = revision
            return page

    @staticmethod
    def bulk_eligibility(track_ids):
        args = []
        statuses = "'ready','pending','searching','review','not_found','failed'"
        if track_ids is not None:
            statuses += ",'skipped'"
        where = f'''t.status IN ({statuses}) AND NOT EXISTS
            (SELECT 1 FROM bulk_batches b WHERE b.id=t.bulk_batch_id AND
            (b.confirmed_count IS NULL OR (b.approve_remaining=1 AND t.bulk_search=1 AND t.status IN ('pending','searching'))))'''
        if track_ids is not None:
            where += ' AND t.id IN (SELECT value FROM json_each(?))'
            args.append(json.dumps(track_ids))
        return where, args

    def bulk_count(self, scope, track_ids=None):
        where, args = track_conditions(scope)
        eligible, eligible_args = self.bulk_eligibility(track_ids)
        with self.connect() as db:
            return db.execute(f'SELECT COUNT(*) FROM tracks t WHERE {where} AND {eligible}', (*args, *eligible_args)).fetchone()[0]

    def prepare_bulk(self, scope, track_ids=None, *, download_directly=False):
        where, args = track_conditions(scope)
        eligible, eligible_args = self.bulk_eligibility(track_ids)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            playlist = db.execute('SELECT name FROM playlists WHERE id=?', (scope.playlist_id,)).fetchone()
            name = playlist['name'] if playlist else 'Selected tracks' if track_ids is not None else 'Your library'
            batch_id = db.execute('INSERT INTO bulk_batches(name,created_at) VALUES (?,?)', (name, time.time())).lastrowid
            count = db.execute('''UPDATE tracks AS t SET bulk_batch_id=?, review_only=1, selected=NULL, batch_id=NULL,
                progress=0, error=NULL, bulk_warning=NULL, updated_at=?, bulk_search=(status!='review'),
                hold_reason=NULL, active_transfer_id=NULL, interactive=CASE WHEN status IN ('pending','searching') THEN interactive ELSE 0 END,
                bulk_best=CASE WHEN status='review' AND json_extract(candidates,'$[0].strong')
                    THEN json_extract(candidates,'$[0]') END,
                bulk_fallback=CASE WHEN status='review' AND json_extract(candidates,'$[0].strong') THEN COALESCE(
                    (SELECT value FROM json_each(t.candidates) WHERE json_extract(value,'$.strong')
                       AND json_extract(value,'$.username') != json_extract(t.candidates,'$[0].username') ORDER BY key LIMIT 1),
                    CASE WHEN json_extract(candidates,'$[1].strong') THEN json_extract(candidates,'$[1]') END) END,
                status=CASE WHEN status IN ('review','searching') THEN status ELSE 'pending' END WHERE '''+where+' AND '+eligible,
                (batch_id, time.time(), *args, *eligible_args)).rowcount
            if not count:
                raise ValueError('No eligible tracks match this view. Check the filters or open any existing bulk batch.')
            if download_directly:
                self._approve_bulk_sources(db, batch_id, approve_remaining=True)
            elif db.execute("SELECT 1 FROM tracks WHERE bulk_batch_id=? AND status='pending' LIMIT 1", (batch_id,)).fetchone():
                self.resume_queue(db)
        return {'id': batch_id, 'total': count}

    @staticmethod
    def get_bulk(db, batch_id):
        batch = db.execute('SELECT * FROM bulk_batches WHERE id=?', (batch_id,)).fetchone()
        if batch is None:
            raise ValueError('This bulk batch is no longer available.')
        return dict(batch)

    @staticmethod
    def bulk_stats(db, batch_id):
        return dict(db.execute(f'''SELECT COUNT(*) AS total,
            COUNT(*) FILTER (WHERE status IN ('pending','searching')) AS searching,
            COUNT(*) FILTER (WHERE status='pending') AS queued_searches,
            COUNT(*) FILTER (WHERE status='searching') AS active_searches,
            COUNT(*) FILTER (WHERE status='review' AND bulk_best IS NOT NULL) AS ready,
            COUNT(*) FILTER (WHERE status='review' AND bulk_best IS NULL) AS uncertain,
            COUNT(*) FILTER (WHERE bulk_best IS NOT NULL AND bulk_fallback IS NULL) AS no_fallback,
            COUNT(*) FILTER (WHERE bulk_fallback IS NOT NULL AND json(selected)=json(bulk_fallback)) AS fallback_used,
            COUNT(*) FILTER (WHERE {BULK_ATTENTION}) AS attention_count,
            COUNT(*) FILTER (WHERE status='not_found') AS missing,
            COUNT(*) FILTER (WHERE status='failed') AS failed,
            COUNT(*) FILTER (WHERE status IN ('approved','submitting','queued','downloading')) AS transferring,
            COUNT(*) FILTER (WHERE status='approved') AS approved,
            COUNT(*) FILTER (WHERE status='submitting') AS submitting,
            COUNT(*) FILTER (WHERE status='queued') AS queued,
            COUNT(*) FILTER (WHERE status='downloading') AS downloading,
            COUNT(*) FILTER (WHERE status='held') AS held,
            COUNT(*) FILTER (WHERE status='downloaded' AND collection_state='verified') AS collected,
            COUNT(*) FILTER (WHERE status='downloaded' AND COALESCE(collection_state,'finalizing')='finalizing') AS finalizing,
            COUNT(*) FILTER (WHERE status='downloaded' AND collection_state IN ('missing','unavailable')) AS unavailable_files
            FROM tracks WHERE bulk_batch_id=?''', (batch_id,)).fetchone())

    @staticmethod
    def bulk_revision(db, batch):
        revision = hashlib.sha256()
        revision.update(f"exact:{batch['id']}:{batch['created_at']}\n".encode())
        rows = db.execute('''SELECT id, updated_at, bulk_best, bulk_fallback FROM tracks WHERE bulk_batch_id=? AND status='review'
            AND bulk_best IS NOT NULL ORDER BY id''', (batch['id'],))
        for row in rows:
            revision.update(json.dumps(tuple(row)).encode())
        return revision.hexdigest()

    def streaming_revision(self, db, batch):
        preferences = matching_preferences(self.read_settings(db))
        return hashlib.sha256(f"stream:{batch['id']}:{batch['created_at']}:{preferences}".encode()).hexdigest()

    def bulk_plan(self, batch_id, limit, offset, *, attention=False):
        with self.connect() as db:
            db.execute('BEGIN')
            batch = self.get_bulk(db, batch_id)
            stats = self.bulk_stats(db, batch_id)
            draft = batch['confirmed_count'] is None
            revision = self.bulk_revision(db, batch) if draft and not stats['searching'] and stats['ready'] else None
            streaming_revision = self.streaming_revision(db, batch) if draft and stats['searching'] else None
            where = 'bulk_batch_id=?'+(' AND '+BULK_ATTENTION if attention else '')
            rows = db.execute('''SELECT id,title,artist,status,bulk_best,bulk_fallback,bulk_warning,selected,error,interactive,collection_state
                FROM tracks WHERE '''+where+' ORDER BY id LIMIT ? OFFSET ?', (batch_id, limit, offset))
            return batch | stats | {'revision': revision, 'streaming_revision': streaming_revision,
                'listed_total': stats['attention_count'] if attention else stats['total'], 'items': [self.decode(row) for row in rows]}

    def confirm_bulk(self, batch_id, revision, *, approve_remaining=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            batch = self.get_bulk(db, batch_id)
            if batch['confirmed_count'] is not None:
                return batch['confirmed_count']
            stats = self.bulk_stats(db, batch_id)
            if approve_remaining:
                valid = (stats['ready'] or stats['searching']) and revision == self.streaming_revision(db, batch)
            else:
                valid = not stats['searching'] and stats['ready'] and revision == self.bulk_revision(db, batch)
            if not valid:
                raise ValueError('The matches changed. Review the refreshed batch before confirming.')
            return self._approve_bulk_sources(db, batch_id, approve_remaining=approve_remaining)

    def _approve_bulk_sources(self, db, batch_id, *, approve_remaining):
        count = db.execute('''UPDATE tracks SET status='approved', selected=bulk_best, updated_at=?,
            bulk_warning=CASE WHEN bulk_fallback IS NULL THEN ? END
            WHERE bulk_batch_id=? AND status='review' AND bulk_best IS NOT NULL''', (time.time(), NO_FALLBACK_WARNING, batch_id)).rowcount
        db.execute('UPDATE bulk_batches SET confirmed_count=?, approve_remaining=? WHERE id=?', (count, approve_remaining, batch_id))
        self.resume_queue(db)
        return count

    def cancel_bulk(self, batch_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.get_bulk(db, batch_id)['confirmed_count'] is not None:
                raise ValueError('This batch has already been confirmed. Pause the queue or manage transfers in slskd.')
            db.execute('''UPDATE tracks SET bulk_batch_id=NULL, bulk_best=NULL, bulk_fallback=NULL, bulk_search=0,
                status=CASE WHEN status='pending' AND interactive=0 THEN 'ready' ELSE status END, updated_at=?
                WHERE bulk_batch_id=?''', (time.time(), batch_id))
            db.execute('DELETE FROM bulk_batches WHERE id=?', (batch_id,))

    def summary(self):
        with self.connect() as db:
            db.execute('BEGIN')
            revision = self.read_library_revision(db)
            counts = {r['label']: r['count'] for r in db.execute('''SELECT CASE WHEN status='downloaded'
                AND collection_state IS NOT 'verified' THEN COALESCE(collection_state,'finalizing')
                ELSE status END AS label, COUNT(*) AS count FROM tracks GROUP BY label''')}
            playlists = [dict(r) for r in db.execute('''SELECT p.*,COUNT(pt.track_id) track_count,
                SUM(CASE WHEN t.status='downloaded' AND t.collection_state='verified' THEN 1 ELSE 0 END) downloaded
                FROM playlists p LEFT JOIN playlist_tracks pt ON p.id=pt.playlist_id
                LEFT JOIN tracks t ON t.id=pt.track_id GROUP BY p.id ORDER BY p.imported_at DESC''')]
            memberships = db.execute('SELECT COUNT(*) FROM playlist_tracks').fetchone()[0]
            batches = [dict(r) for r in db.execute('''SELECT b.* FROM bulk_batches b WHERE b.confirmed_count IS NULL
                OR b.id IN (SELECT id FROM bulk_batches ORDER BY id DESC LIMIT 20) OR EXISTS (SELECT 1 FROM tracks t WHERE t.bulk_batch_id=b.id
                AND (t.status IN ('approved','submitting','queued','downloading','held') OR
                (t.bulk_search=1 AND t.status IN ('pending','searching')))) ORDER BY b.id DESC''')]
        return {'counts': counts, 'playlists': playlists, 'total': sum(counts.values()),
                'duplicates_saved': max(0, memberships - sum(counts.values())), 'bulk_batches': batches,
                'tracks_revision': revision}
