import json
import os
from pathlib import Path, PurePosixPath
import stat
import uuid

from mutagen import File

from .models import Track


AUDIO_EXTENSIONS = {'.flac', '.mp3', '.m4a', '.ogg', '.opus', '.wav', '.aiff', '.aif'}


def completed_download_path(downloads, completions, transfer_id):
    try:
        identity = uuid.UUID(transfer_id)
        event = json.loads((completions / f'{identity}.json').read_text(encoding='utf-8'))
        if event['type'] != 'DownloadFileComplete' or uuid.UUID(event['transfer']['id']) != identity:
            return None
        relative = PurePosixPath(event['localFile']['path'])
        if relative.is_absolute() or '..' in relative.parts or relative.suffix.casefold() not in AUDIO_EXTENSIONS:
            return None
        path = downloads.joinpath(*relative.parts)
        if path.resolve(strict=True) != path:
            return None
        info = path.stat()
        if stat.S_ISREG(info.st_mode) and info.st_size == event['transfer']['size']:
            return str(path)
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None


def link_completed_downloads(db, downloads, completions):
    if not completions.is_dir() or not downloads.is_dir():
        return
    downloads = downloads.resolve()
    with db.connect() as conn:
        tracks = conn.execute('''SELECT id, download_transfer_id FROM tracks
            WHERE status='downloaded' AND local_path IS NULL AND download_transfer_id IS NOT NULL''').fetchall()
    links = []
    for track in tracks:
        transfer_id = track['download_transfer_id']
        if path := completed_download_path(downloads, completions, transfer_id):
            links.append((path, track['id'], transfer_id))
    if links:
        with db.connect() as conn:
            conn.executemany('''UPDATE tracks SET local_path=? WHERE id=? AND download_transfer_id=?
                AND status='downloaded' AND local_path IS NULL''', links)


def scan_library(db, roots):
    indexed, untagged, errors = 0, 0, 0
    paths, warnings = set(), []
    scanned_roots = []
    with db.connect() as conn:
        existing = {r['path']: r['mtime'] for r in conn.execute('SELECT path,mtime FROM local_files')}
    for root in roots:
        if not root.is_dir():
            warnings.append(f'Music folder unavailable: {root}')
            continue
        root = root.resolve()
        scanned_roots.append(root)
        def walk_error(_error):
            nonlocal errors
            errors += 1
        for parent, _, names in os.walk(root, onerror=walk_error, followlinks=False):
            for name in names:
                path = Path(parent) / name
                if path.suffix.casefold() not in AUDIO_EXTENSIONS or path.is_symlink():
                    continue
                absolute = str(path.resolve())
                paths.add(absolute)
                try:
                    mtime = path.stat().st_mtime
                    if existing.get(absolute) == mtime:
                        indexed += 1
                        continue
                    audio = File(path, easy=True)
                    title = (audio.get('title') or [''])[0] if audio else ''
                    artists = audio.get('artist') or [] if audio else []
                    if not title or not artists:
                        with db.connect() as conn:
                            conn.execute('DELETE FROM local_files WHERE path=?', (absolute,))
                        untagged += 1
                        continue
                    track = Track(title, [a.strip() for part in artists for a in part.split(';') if a.strip()],
                        duration_ms=int(audio.info.length * 1000), isrc=(audio.get('isrc') or [''])[0].upper())
                    with db.connect() as conn:
                        conn.execute('INSERT OR REPLACE INTO local_files VALUES (?,?,?,?,?)',
                            (absolute, track.metadata_key, track.isrc, track.duration_ms, mtime))
                    indexed += 1
                except Exception:
                    errors += 1
    matched, relinked = 0, 0
    with db.connect() as conn:
        # Only discard entries whose files actually disappeared, even if a mounted folder is unavailable.
        for row in conn.execute('SELECT path FROM local_files').fetchall():
            if row['path'] not in paths and not Path(row['path']).is_file():
                conn.execute('DELETE FROM local_files WHERE path=?', (row['path'],))
        matchable = "('ready','pending','review','not_found','failed','approved')"
        rows = conn.execute("SELECT * FROM tracks WHERE status='downloaded' OR status IN "+matchable).fetchall()
        for row in rows:
            previous = Path(row['local_path']) if row['local_path'] else None
            if row['status'] == 'downloaded' and previous and previous.is_file():
                continue
            item = db.decode(row)
            track = Track(item['title'], item['artists'], item['album'], item['duration_ms'], item['spotify_id'], item['isrc'])
            local = db.local_match(conn, track)
            if row['status'] == 'downloaded':
                if local or (previous and not errors and any(previous.is_relative_to(root) for root in scanned_roots)):
                    updated = conn.execute("UPDATE tracks SET local_path=? WHERE id=? AND status='downloaded' AND local_path IS ?",
                                           (local, item['id'], item['local_path'])).rowcount
                    if local:
                        relinked += updated
            elif local:
                matched += conn.execute("UPDATE tracks SET status='downloaded',local_path=?,progress=100,error=NULL WHERE id=? AND status IN "+matchable,
                    (local, item['id'])).rowcount
    return {'indexed': indexed, 'untagged': untagged, 'errors': errors, 'matched': matched, 'relinked': relinked, 'warnings': warnings}
