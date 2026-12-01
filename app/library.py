import json
import os
import stat
import uuid
from pathlib import Path, PurePosixPath

from mutagen import File

from .models import Track


AUDIO_EXTENSIONS = {'.flac', '.mp3', '.m4a', '.ogg', '.opus', '.wav', '.aiff', '.aif'}
MATCHABLE = "('ready','pending','searching','review','not_found','failed','approved')"
SCAN_INTERVAL = 60


def location_state(path, roots, unavailable=()):
    try:
        if stat.S_ISREG(path.stat().st_mode):
            return 'verified'
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return 'unavailable'
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        return 'unavailable'
    if any(path.is_relative_to(folder) for folder in unavailable):
        return 'unavailable'
    for root in sorted(roots, key=lambda folder: len(folder.parts), reverse=True):
        if path.is_relative_to(root):
            try:
                with os.scandir(root):
                    return 'missing'
            except OSError:
                return 'unavailable'
    return 'unavailable'


def completion_target(downloads, completions, transfer_id):
    try:
        identity = uuid.UUID(transfer_id)
        event = json.loads((completions / f'{identity}.json').read_text(encoding='utf-8'))
        if event['type'] != 'DownloadFileComplete' or uuid.UUID(event['transfer']['id']) != identity:
            return None
        relative = PurePosixPath(event['localFile']['path'])
        if relative.is_absolute() or '..' in relative.parts or relative.suffix.casefold() not in AUDIO_EXTENSIONS:
            return None
        path = downloads.joinpath(*relative.parts)
        if path.resolve() == path:
            return path, event['transfer']['size']
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
        return None


def audio_index_entry(path, info):
    audio = File(path, easy=True)
    title = (audio.get('title') or [''])[0] if audio else ''
    artists = audio.get('artist') or [] if audio else []
    artists = [part.strip() for value in artists for part in value.split(';') if part.strip()]
    if not title.strip() or not artists:
        # Remember untagged files so unchanged files need no repeat tag read.
        return str(path), '', '', 0, info.st_mtime
    track = Track(title, artists, duration_ms=int(audio.info.length * 1000),
                  isrc=(audio.get('isrc') or [''])[0].upper())
    return str(path), track.metadata_key, track.isrc, track.duration_ms, info.st_mtime


def link_completed_downloads(db, downloads, completions):
    if not completions.is_dir():
        return
    downloads = downloads.resolve()
    with db.connect() as conn:
        tracks = conn.execute('''SELECT id, download_transfer_id FROM tracks
            WHERE status='downloaded' AND download_transfer_id IS NOT NULL AND local_path IS NULL''').fetchall()
    for track in tracks:
        transfer_id = track['download_transfer_id']
        target = completion_target(downloads, completions, transfer_id)
        if not target:
            continue
        path, size = target
        state = location_state(path, [downloads])
        entry = None
        if state == 'verified':
            try:
                info = path.stat()
                if info.st_size != size:
                    continue
            except OSError:
                continue
            try:
                entry = audio_index_entry(path, info)
            except Exception:
                # The receipt can verify this transfer independently of tag readability.
                pass
        with db.connect() as conn:
            conn.execute('''UPDATE tracks SET local_path=?, collection_state=? WHERE id=? AND download_transfer_id=?
                AND status='downloaded' AND local_path IS NULL AND collection_state IS NOT ?''',
                (str(path) if state == 'verified' else None, state, track['id'], transfer_id, state))
            if entry:
                conn.execute('INSERT OR REPLACE INTO local_files VALUES (?,?,?,?,?)', entry)


def scan_library(db, roots):
    indexed, untagged, errors = 0, 0, 0
    roots = list(dict.fromkeys(root.resolve() for root in roots))
    seen, changes, unavailable, warnings = set(), [], set(), []
    with db.connect() as conn:
        existing = {r['path']: r for r in conn.execute('SELECT path,mtime,metadata_key FROM local_files')}

    def walk_error(exc):
        nonlocal errors
        errors += 1
        unavailable.add(Path(exc.filename))

    for root in roots:
        try:
            with os.scandir(root):
                pass
        except OSError:
            unavailable.add(root)
            warnings.append(f'Music folder unavailable: {root}')
            continue
        for parent, _, names in os.walk(root, onerror=walk_error, followlinks=False):
            for name in names:
                path = Path(parent) / name
                absolute = str(path)
                if absolute in seen or path.suffix.casefold() not in AUDIO_EXTENSIONS or path.is_symlink():
                    continue
                seen.add(absolute)
                try:
                    info = path.stat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    previous = existing.get(absolute)
                    if previous is not None and previous['mtime'] == info.st_mtime:
                        tagged = bool(previous['metadata_key'])
                    else:
                        entry = audio_index_entry(path, info)
                        if path.stat().st_mtime != info.st_mtime:
                            continue
                        changes.append((*entry, previous['mtime'] if previous else None))
                        tagged = bool(entry[1])
                    indexed += tagged
                    untagged += not tagged
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except Exception:
                    errors += 1
    removed = [(path, row['mtime']) for path, row in existing.items()
               if path not in seen and location_state(Path(path), roots, unavailable) == 'missing']
    with db.connect() as conn:
        conn.executemany('''INSERT INTO local_files VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
            metadata_key=excluded.metadata_key, isrc=excluded.isrc, duration_ms=excluded.duration_ms, mtime=excluded.mtime
            WHERE local_files.mtime IS ?''', changes)
        conn.executemany('DELETE FROM local_files WHERE path=? AND mtime=?', removed)

    matched, relinked = update_collection(db, roots, unavailable)
    return {'indexed': indexed, 'untagged': untagged, 'errors': errors, 'matched': matched, 'relinked': relinked, 'warnings': warnings}


def update_collection(db, roots, unavailable):
    updates = []
    with db.connect() as conn:
        rows = conn.execute('''SELECT id,title,artists,duration_ms,isrc,status,updated_at,local_path,
            download_transfer_id,collection_state FROM tracks WHERE status='downloaded' OR status IN '''+MATCHABLE)
        for row in rows:
            downloaded = row['status'] == 'downloaded'
            previous = row['local_path']
            if previous:
                state = location_state(Path(previous), roots, unavailable)
            elif row['download_transfer_id']:
                state = row['collection_state'] or 'finalizing'
            else:
                state = 'unavailable' if unavailable or not roots else 'missing'
            path = previous
            if state != 'verified':
                track = Track(row['title'], json.loads(row['artists']), duration_ms=row['duration_ms'], isrc=row['isrc'])
                if match := db.local_match(conn, track):
                    path, state = match, 'verified'
            if (downloaded and (path, state) != (previous, row['collection_state'])) or (not downloaded and state == 'verified'):
                updates.append((path, state, row['id'], row['status'], row['updated_at'], previous, row['collection_state']))

    matched, relinked = 0, 0
    with db.connect() as conn:
        for path, state, track_id, status, updated_at, previous, prior_state in updates:
            count = conn.execute('''UPDATE tracks SET local_path=?, collection_state=?, status='downloaded',
                progress=100,error=NULL,bulk_warning=NULL,bulk_search=0 WHERE id=? AND status=? AND updated_at=?
                AND local_path IS ? AND collection_state IS ?''',
                (path, state, track_id, status, updated_at, previous, prior_state)).rowcount
            if status != 'downloaded':
                matched += count
            elif state == 'verified' and path != previous:
                relinked += count
    return matched, relinked
