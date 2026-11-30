import asyncio
import json
import logging
import re
import sqlite3
from collections import defaultdict
from contextlib import closing

import httpx

from .genre_catalog import CATALOG_NAME
from .models import genre_tags, isrc_key, normalize


log = logging.getLogger(__name__)
ISRC = re.compile(r'[A-Z]{2}[A-Z0-9]{3}[0-9]{7}\Z')


def beatport_match(db, track):
    title = normalize(track['title'])
    matches = [
        row for row in db.execute('SELECT title,mix,genre,style,bpm FROM beatport WHERE isrc=? AND ABS(duration-?)<=3000',
                                  (isrc_key(track['isrc']), track['duration_ms']))
        if title in (normalize(row[0]), normalize(f'{row[0]} {row[1]}'))
    ]
    genres = {row[2] for row in matches}
    if len(genres) != 1:
        return [], None
    styles = {row[3] for row in matches if row[3]}
    tempos = {row[4] for row in matches if row[4] is not None and 40 <= row[4] <= 250}
    return genre_tags([next(iter(genres)), *styles] if len(styles) == 1 else genres), (
        next(iter(tempos)) if len(tempos) == 1 else None
    )


def bandcamp_match(db, track):
    candidates = []
    for kind, value in (('spotify', track['spotify_id']), ('isrc', isrc_key(track['isrc']))):
        if value:
            candidates.extend(json.loads(row[0]) for row in db.execute(
                'SELECT tags FROM bandcamp WHERE kind=? AND identity=?', (kind, value)))
    return genre_tags(tag for tags in candidates for tag in tags)


def release_match(db, track, artists):
    album, year = normalize(track['album']), track['release_year']
    if album and year and artists:
        matched_releases = {
            release: json.loads(tags) for release, credits, tags in db.execute(
                'SELECT release,credits,tags FROM discogs WHERE album=? AND year=? AND artist=?',
                (album, year, artists[0]))
            if all(set(group).intersection(artists) for group in json.loads(credits))
        }
        if len(matched_releases) == 1:
            return next(iter(matched_releases.values()))
    return []


def local_matches(path, tracks):
    if not path.is_file():
        return [], 'The local genre catalog is unavailable.'
    updates = []
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        sources = {row[0] for row in db.execute('SELECT name FROM sources')}
        for track in tracks:
            tags, bpm = [], None
            if 'Beatport' in sources and track['isrc'] and track['duration_ms']:
                tags, bpm = beatport_match(db, track)
            if 'Bandcamp' in sources:
                tags = genre_tags(tags + bandcamp_match(db, track))
            if not (tags or track['genres']):
                artists = [name for artist in track['artists'] if (name := normalize(artist))]
                if 'Discogs' in sources:
                    tags = release_match(db, track, artists)
                if 'MusicBrainz' in sources and not tags and artists:
                    candidates = db.execute('SELECT tags FROM musicbrainz WHERE artist=? LIMIT 2', (artists[0],)).fetchall()
                    if len(candidates) == 1:
                        tags = json.loads(candidates[0][0])
            if tags or (bpm is not None and track['bpm'] is None):
                updates.append((track['id'], tags, bpm))
    return updates, None


class GenreEnrichment:
    def __init__(self, config, db, client):
        self.config = config
        self.db = db
        self.client = client
        self.wakeup = asyncio.Event()
        self.task = None
        self.local_lock = asyncio.Lock()
        self.online_lock = asyncio.Lock()

    def start(self):
        self.wakeup.set()
        self.task = asyncio.create_task(self.run())

    def notify(self):
        self.wakeup.set()

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def run(self):
        await asyncio.to_thread(self.db.recover_genre_jobs)
        running = {}
        async with asyncio.TaskGroup() as tasks:
            while True:
                try:
                    await asyncio.wait_for(self.wakeup.wait(), timeout=5)
                except TimeoutError:
                    pass  # A request can end while its import transaction is still committing.
                self.wakeup.clear()
                while job := await asyncio.to_thread(self.db.claim_genre_job):
                    playlist_id = job[0]
                    if previous := running.get(playlist_id):
                        previous.cancel()
                    task = tasks.create_task(self.process_safely(job))
                    running[playlist_id] = task
                    task.add_done_callback(lambda done, key=playlist_id: self.clear_finished(running, key, done))

    @staticmethod
    def clear_finished(running, playlist_id, task):
        if running.get(playlist_id) is task:
            del running[playlist_id]

    async def process_safely(self, job):
        try:
            await self.process(job)
        except Exception as error:
            log.warning('Genre enrichment failed for playlist %s: %s', job[0], type(error).__name__)
            await asyncio.to_thread(self.db.save_genre_job, job, phase='error',
                                    warning='Genre lookup failed. Refresh the playlist to try again.')

    async def process(self, job):
        async with self.local_lock:
            warnings = await self.apply_local(job)
        if warnings is None:
            return
        if self.config.apple_music_token or self.config.genre_deezer_enabled:
            async with self.online_lock:
                await self.apply_online(job, warnings)
        await asyncio.to_thread(self.db.save_genre_job, job, phase='complete', warning=' '.join(warnings) or None)

    async def apply_local(self, job):
        tracks = await asyncio.to_thread(self.db.genre_job_tracks, job[0])
        try:
            updates, warning = await asyncio.to_thread(local_matches, self.config.data_dir / CATALOG_NAME, tracks)
        except sqlite3.Error:
            updates, warning = [], 'The local genre catalog could not be read.'
        if not await asyncio.to_thread(self.db.save_genre_job, job, updates):
            return None
        return [warning] if warning else []

    async def apply_online(self, job, warnings):
        providers = [
            ('Apple Music', self.apple_matches, self.config.apple_music_token),
            ('Deezer', self.deezer_matches, self.config.genre_deezer_enabled),
        ]
        for name, lookup, enabled in providers:
            if not enabled:
                continue
            tracks = await asyncio.to_thread(self.db.genre_job_tracks, job[0])
            unmatched = defaultdict(list)
            for track in tracks:
                identity = isrc_key(track['isrc'])
                if not track['genres'] and ISRC.fullmatch(identity):
                    unmatched[identity].append(track['id'])
            try:
                async for matches in lookup(unmatched):
                    if not await asyncio.to_thread(self.db.save_genre_job, job, matches):
                        return
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
                log.warning('%s genre lookup paused: %s', name, type(error).__name__)
                warnings.append(f'{name} lookup paused.')

    async def apple_matches(self, unmatched):
        identities = list(unmatched)
        url = f'https://api.music.apple.com/v1/catalog/{self.config.apple_music_storefront}/songs'
        for start in range(0, len(identities), 25):
            batch = identities[start:start + 25]
            response = await self.client.get(url, params={'filter[isrc]': ','.join(batch)},
                headers={'Authorization': 'Bearer ' + self.config.apple_music_token}, timeout=8)
            response.raise_for_status()
            candidates = defaultdict(list)
            for song in response.json()['data']:
                attributes = song['attributes']
                identity = attributes['isrc']
                if identity in batch:
                    candidates[identity].append({tag for tag in attributes['genreNames'] if normalize(tag) != 'music'})
            yield [(track_id, sorted(common, key=str.casefold), None)
                   for identity, sets in candidates.items() if (common := set.intersection(*sets))
                   for track_id in unmatched[identity]]

    async def deezer_json(self, path):
        response = await self.client.get('https://api.deezer.com/' + path,
                                         headers={'Accept-Language': 'en'}, timeout=8)
        response.raise_for_status()
        data = response.json()
        await asyncio.sleep(1)
        if not isinstance(data, dict):
            raise ValueError('Deezer returned unexpected catalog data.')
        if error := data.get('error'):
            if error.get('code') == 800:
                return {}
            raise ValueError('Deezer did not complete the lookup.')
        return data

    async def deezer_matches(self, unmatched):
        albums = {}
        for identity, track_ids in unmatched.items():
            track = await self.deezer_json(f'track/isrc:{identity}')
            album_id = (track.get('album') or {}).get('id')
            if track.get('isrc') == identity and isinstance(album_id, int) and album_id > 0:
                if album_id not in albums:
                    album = await self.deezer_json(f'album/{album_id}')
                    albums[album_id] = genre_tags(item.get('name') for item in (album.get('genres') or {}).get('data', []))
                if albums[album_id]:
                    yield [(track_id, albums[album_id], None) for track_id in track_ids]
