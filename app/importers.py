import csv
import io
import re

from .models import Track, genre_tags, release_year, spotify_id, tempo


def parse_csv(data: bytes) -> tuple[list[Track], int]:
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValueError('Save the CSV as UTF-8 and try again.') from exc
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        raise ValueError('The CSV is empty.')
    headers = {h.strip().casefold() for h in reader.fieldnames if h}
    if not headers.intersection({'track name', 'title', 'name'}) or not headers.intersection({'artist name(s)', 'artists', 'artist'}):
        raise ValueError('CSV needs Track Name and Artist Name(s), or title and artist columns.')
    tracks, skipped = [], 0
    for raw in reader:
        row = {k.strip().casefold(): (v or '').strip() for k, v in raw.items() if k and isinstance(v, str)}
        def get(*keys):
            return next((row[k] for k in keys if row.get(k)), '')
        title, artist = get('track name', 'title', 'name'), get('artist name(s)', 'artists', 'artist')
        uri = get('track uri', 'spotify uri', 'spotify_id', 'uri', 'url')
        artists = [a.strip() for a in artist.split(';') if a.strip()]
        if not title or not artists or uri.startswith(('spotify:episode:', 'spotify:local:')):
            skipped += 1
            continue
        try:
            duration = int(float(get('track duration (ms)', 'duration (ms)', 'duration_ms') or '0'))
            if not duration:
                seconds = get('duration', 'length', 'duration (s)')
                if ':' in seconds:
                    parts = [float(p) for p in seconds.split(':')]
                    duration = int(sum(p * 60 ** i for i, p in enumerate(reversed(parts))) * 1000)
                elif seconds:
                    duration = int(float(seconds) * 1000)
        except (ValueError, OverflowError):
            duration = 0
        genres = genre_tags(';'.join(get(key) for key in ('track genres', 'genre', 'genres', 'style', 'styles',
                                                         'album genres', 'album genre', 'artist genres', 'artist genre', 'genre/style')))
        tracks.append(Track(title, artists, get('album name', 'album'), max(0, duration), spotify_id(uri), get('isrc'),
                            release_year=release_year(get('album release date', 'release date', 'release_date', 'year', 'release year', 'release_year')),
                            genres=genres, bpm=tempo(get('bpm', 'tempo'))))
    if not tracks:
        raise ValueError('No music tracks found in this CSV.')
    return tracks, skipped


def parse_spotify_items(items: list[dict]) -> tuple[list[Track], int]:
    tracks, skipped = [], 0
    for entry in items:
        entry = entry or {}
        item = entry.get('item') or entry.get('track')
        if not item or item.get('type') != 'track' or item.get('is_local') or entry.get('is_local'):
            skipped += 1
            continue
        credits = [a for a in item.get('artists') or [] if a and a.get('name')]
        artists = [a['name'] for a in credits]
        if not artists or not item.get('name'):
            skipped += 1
            continue
        album = item.get('album') or {}
        identities = item.get('external_ids') or {}
        genres = genre_tags(item.get('genres')) or genre_tags(album.get('genres')) or genre_tags(credits[0].get('genres'))
        tracks.append(Track(item['name'], artists, album.get('name') or '', item.get('duration_ms') or 0,
                            item.get('id') or '', identities.get('isrc') or '',
                            release_year=release_year(album.get('release_date')), genres=genres,
                            bpm=tempo(item.get('tempo')), spotify_artist_id=credits[0].get('id') or ''))
    return tracks, skipped
