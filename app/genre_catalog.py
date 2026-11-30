"""Build the local genre catalog from published snapshots and verified CSVs."""

import argparse
import csv
import gzip
import io
import json
import os
import re
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

from .importers import parse_csv
from .models import genre_tags, isrc_key, normalize, tempo


CATALOG_NAME = 'genre-catalog.sqlite3'
DISCOGS_SUFFIX = re.compile(r' \(\d+\)$')


@contextmanager
def csv_source(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive, archive.open('bp_track.csv') as raw:
            with io.TextIOWrapper(raw, encoding='utf-8-sig', newline='') as stream:
                yield csv.DictReader(stream)
    else:
        with path.open(encoding='utf-8-sig', newline='') as stream:
            yield csv.DictReader(stream)


def beatport_tracks(tracks, genres, subgenres):
    with csv_source(genres) as source:
        genre_names = {row['genre_id']: row['genre_name'] for row in source}
    with csv_source(subgenres) as source:
        subgenre_names = {row['subgenre_id']: row['subgenre_name'] for row in source}
    with csv_source(tracks) as source:
        for row in source:
            if not row['isrc'] or not (row['duration_ms'] or '').isdigit() or row['genre_id'] not in genre_names:
                continue
            yield (isrc_key(row['isrc']), row['title'] or '', row['mix'] or '', int(row['duration_ms']),
                   genre_names[row['genre_id']], subgenre_names.get(row['subgenre_id'], ''), tempo(row['bpm']))


def discogs_releases(path):
    with gzip.open(path, 'rb') as stream:
        events = ET.iterparse(stream, events=('start', 'end'))
        _, root = next(events)
        for event, release in events:
            if event != 'end' or release.tag != 'master':
                continue
            year = release.findtext('year') or ''
            if year.isdigit():
                artists = [
                    sorted({normalize(DISCOGS_SUFFIX.sub('', value))
                            for value in (artist.findtext('name'), artist.findtext('anv')) if value})
                    for artist in release.findall('./artists/artist')
                ]
                tags = genre_tags(item.text.replace(', ', ' / ') for section in ('genres/genre', 'styles/style')
                                  for item in release.findall(section) if item.text)
                if artists and not any(set(group) & {'various', 'various artists', 'unknown artist'} for group in artists):
                    for primary in artists[0]:
                        yield (normalize(release.findtext('title') or ''), int(year), primary, release.attrib['id'],
                               json.dumps(artists), json.dumps(tags, ensure_ascii=False))
            root.clear()


def musicbrainz_artists(path, labels):
    with labels.open(encoding='utf-8') as stream:
        genres = {item['id']: item['name'] for item in json.load(stream)['list']}
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        for line in stream:
            artist = json.loads(line)
            votes = sorted(((count, genres[genre]) for genre, count in artist['g'] if genre in genres), reverse=True)
            if votes:
                tags = genre_tags(name for count, name in votes if count >= 2 and count * 2 >= votes[0][0])
                yield normalize(artist['name']), json.dumps(tags, ensure_ascii=False)


def bandcamp_tracks(paths):
    for path in paths:
        tracks, _ = parse_csv(path.read_bytes())
        for track in tracks:
            for kind, value in track.identities():
                if track.genres:
                    yield kind, value, json.dumps(track.genres, ensure_ascii=False)


def build_catalog(output, beatport=None, discogs=None, musicbrainz=None, bandcamp=()):
    output.parent.mkdir(parents=True, exist_ok=True)
    # Readers keep their existing snapshot until the replacement is complete.
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / CATALOG_NAME
        with closing(sqlite3.connect(staged)) as db:
            db.executescript('''
                PRAGMA journal_mode=OFF;
                PRAGMA synchronous=OFF;
                PRAGMA temp_store=MEMORY;
                CREATE TABLE sources (name TEXT PRIMARY KEY);
                CREATE TABLE beatport (isrc TEXT, title TEXT, mix TEXT, duration INTEGER, genre TEXT, style TEXT, bpm REAL);
                CREATE TABLE discogs (album TEXT, year INTEGER, artist TEXT, release TEXT, credits TEXT, tags TEXT);
                CREATE TABLE musicbrainz (artist TEXT, tags TEXT);
                CREATE TABLE bandcamp (kind TEXT, identity TEXT, tags TEXT);
            ''')
            providers = [
                ('Beatport', beatport and beatport_tracks(*beatport), 'beatport', 7, 'isrc'),
                ('Discogs', discogs and discogs_releases(discogs), 'discogs', 6, 'album,year,artist'),
                ('MusicBrainz', musicbrainz and musicbrainz_artists(*musicbrainz), 'musicbrainz', 2, 'artist'),
                ('Bandcamp', bandcamp_tracks(bandcamp) if bandcamp else None, 'bandcamp', 3, 'kind,identity'),
            ]
            for name, records, table, columns, key in providers:
                if records is not None:
                    placeholders = ','.join('?' for _ in range(columns))
                    inserted = db.executemany(f'INSERT INTO {table} VALUES ({placeholders})', records).rowcount
                    if inserted:
                        db.execute('INSERT INTO sources VALUES (?)', (name,))
                    print(f'{name}: {inserted:,} rows', flush=True)
                db.execute(f'CREATE INDEX {table}_lookup ON {table} ({key})')
            db.commit()
        os.replace(staged, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('data/app') / CATALOG_NAME)
    parser.add_argument('--beatport', nargs=3, type=Path, metavar=('TRACKS', 'GENRES', 'SUBGENRES'))
    parser.add_argument('--discogs', type=Path, metavar='MASTERS_XML_GZ')
    parser.add_argument('--musicbrainz', nargs=2, type=Path, metavar=('ARTISTS_JSONL_GZ', 'GENRES_JSON'))
    parser.add_argument('--bandcamp-csv', action='append', type=Path, default=[], metavar='VERIFIED_CSV')
    args = parser.parse_args()
    if not any((args.beatport, args.discogs, args.musicbrainz, args.bandcamp_csv)):
        parser.error('Supply at least one source snapshot or a verified Bandcamp CSV.')
    build_catalog(args.output, args.beatport, args.discogs, args.musicbrainz, tuple(args.bandcamp_csv))


if __name__ == '__main__':
    main()
