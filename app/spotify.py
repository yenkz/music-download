import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
from collections import defaultdict
from urllib.parse import urlencode, urlparse

import httpx

from .importers import parse_spotify_items
from .models import genre_tags, spotify_id, tempo


SCOPES = 'playlist-read-private playlist-read-collaborative user-library-read'


class SpotifyError(Exception):
    pass


class Spotify:
    def __init__(self, config, client):
        self.config, self.client = config, client
        self.token_path = config.data_dir / 'spotify-token.json'
        self.tokens = json.loads(self.token_path.read_text()) if self.token_path.exists() else {}
        self.pending = {}
        self.lock = asyncio.Lock()
        self._connection_revision = 0

    @property
    def can_read_liked_songs(self):
        return 'user-library-read' in (self.tokens.get('scope') or '').split()

    def start_auth(self, *, import_liked_songs=False):
        if not self.config.spotify_client_id:
            raise SpotifyError('Set SPOTIFY_CLIENT_ID in .env, then restart the app. No client secret is needed.')
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if now - v['created'] < 600}
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        self.pending[state] = {'verifier': verifier, 'created': now, 'import_liked_songs': import_liked_songs}
        return state, 'https://accounts.spotify.com/authorize?' + urlencode({
            'client_id': self.config.spotify_client_id, 'response_type': 'code',
            'redirect_uri': self.config.spotify_redirect_uri, 'scope': SCOPES,
            'state': state, 'code_challenge_method': 'S256', 'code_challenge': challenge})

    async def callback(self, code, state, cookie):
        pending = self.pending.pop(state, None)
        if not pending or not cookie or not secrets.compare_digest(cookie, state) or time.time() - pending['created'] > 600:
            raise SpotifyError('Spotify login expired or state was invalid. Connect again from the app.')
        await self.token_request({'grant_type': 'authorization_code', 'code': code,
            'redirect_uri': self.config.spotify_redirect_uri, 'code_verifier': pending['verifier']})
        return pending['import_liked_songs']

    async def token_request(self, values):
        revision = self._connection_revision
        response = await self.client.post('https://accounts.spotify.com/api/token', data={'client_id': self.config.spotify_client_id, **values})
        if revision != self._connection_revision:
            raise SpotifyError('The Spotify connection changed. Connect again from the app.')
        if response.status_code != 200:
            raise SpotifyError('Spotify authentication failed. Check your Client ID and exact redirect URI, then reconnect.')
        result = response.json()
        previous = self.tokens if values['grant_type'] == 'refresh_token' else {'scope': SCOPES}
        self.tokens = {**previous, **result, 'expires_at': time.time() + result['expires_in'] - 60}
        temporary = self.token_path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as file:
            json.dump(self.tokens, file)
        temporary.replace(self.token_path)
        if values['grant_type'] == 'authorization_code':
            self._connection_revision += 1

    async def access_token(self):
        async with self.lock:
            if not self.tokens:
                raise SpotifyError('Connect Spotify first, or import an Exportify CSV.')
            if time.time() >= self.tokens.get('expires_at', 0):
                await self.token_request({'grant_type': 'refresh_token', 'refresh_token': self.tokens['refresh_token']})
            return self.tokens['access_token']

    async def get(self, path, params=None, *, retry_rate_limit=True):
        url = path if path.startswith('https://') else 'https://api.spotify.com/v1/' + path
        if urlparse(url).netloc != 'api.spotify.com':
            raise SpotifyError('Unexpected Spotify pagination URL.')
        for attempt in range(4):
            token = await self.access_token()
            try:
                response = await self.client.get(url, params=params, headers={'Authorization': 'Bearer '+token})
            except httpx.TransportError:
                if attempt == 3:
                    raise
                await asyncio.sleep(.5 * 2**attempt)
                continue
            if response.status_code == 429 and retry_rate_limit:
                wait = max(1, int(response.headers.get('Retry-After', '5')))
                if attempt == 3 or wait > 60:
                    raise SpotifyError(f'Spotify rate limit reached. Try again in {wait} seconds.')
                await asyncio.sleep(wait)
                continue
            if response.status_code == 401 and attempt == 0:
                self.tokens['expires_at'] = 0
                continue
            if response.status_code in (500, 502, 503, 504) and attempt < 3:
                await asyncio.sleep(.5 * 2**attempt)
                continue
            return response

    async def pages(self, path, *, forbidden_message=None, min_page_size=None):
        seen = set()
        while path:
            if path in seen:
                raise SpotifyError('Spotify returned a repeated page. Try the import again.')
            seen.add(path)
            response = await self.get(path)
            if response.status_code in (500, 502, 503, 504) and min_page_size is not None:
                page_url = httpx.URL(path)
                limit = int(page_url.params.get('limit', 50))
                if limit > min_page_size:
                    path = str(page_url.copy_set_param('limit', max(min_page_size, limit // 2)))
                    continue
            if response.status_code == 403 and forbidden_message:
                raise SpotifyError(forbidden_message)
            if response.status_code != 200:
                self.raise_api_error(response)
            data = response.json()
            yield data
            path = data.get('next')

    async def paginated(self, path):
        items = []
        async for page in self.pages(path):
            items.extend(page.get('items', []))
        return items

    @staticmethod
    def raise_api_error(response):
        if response.status_code == 403:
            raise SpotifyError('Spotify denied access. Development-mode apps may require Premium, an allowlisted account, and a playlist you own or collaborate on. Use an Exportify CSV if this playlist is unavailable.')
        if response.status_code == 404:
            raise SpotifyError('Playlist unavailable. Check the link and Spotify permissions, or import an Exportify CSV.')
        raise SpotifyError(f'Spotify API returned HTTP {response.status_code}. Try reconnecting or use CSV import.')

    async def playlists(self):
        items = await self.paginated('me/playlists?limit=50')
        return [{'id': p['id'], 'name': p['name'], 'owner': p.get('owner', {}).get('display_name', ''),
                 'count': (p.get('items') or p.get('tracks') or {}).get('total')} for p in items if p]

    async def playlist(self, url):
        identity = spotify_id(url, 'playlist')
        if not identity:
            raise SpotifyError('Enter a Spotify playlist link, URI, or 22-character playlist ID.')
        response = await self.get('playlists/'+identity)
        if response.status_code != 200:
            self.raise_api_error(response)
        info = response.json()
        # Extended/older integrations may still use /tracks and the track field.
        response = await self.get(f'playlists/{identity}/items?limit=50')
        if response.status_code in (403, 404):
            response = await self.get(f'playlists/{identity}/tracks?limit=50')
        if response.status_code != 200:
            self.raise_api_error(response)
        page = response.json()
        items = page.get('items', [])
        if page.get('next'):
            items.extend(await self.paginated(page['next']))
        if not items and ((info.get('items') or info.get('tracks') or {}).get('total', 0) > 0):
            raise SpotifyError('Spotify hid this playlist’s contents. Import its Exportify CSV instead.')
        tracks, skipped = parse_spotify_items(items)
        return identity, info['name'], tracks, skipped

    def require_liked_songs_access(self):
        if not self.can_read_liked_songs:
            raise SpotifyError('Connect or reconnect Spotify and grant access to your saved library, or import a Liked Songs CSV.')

    async def read_liked_songs(self, on_page=None):
        self.require_liked_songs_access()
        revision = self._connection_revision
        tracks, skipped = [], 0
        message = 'Spotify denied access to Liked Songs. Check the account permissions or import a Liked Songs CSV.'
        async for page in self.pages('me/tracks?limit=50', forbidden_message=message, min_page_size=5):
            if revision != self._connection_revision:
                raise SpotifyError('The Spotify connection changed. Start the Liked Songs import again.')
            parsed, skipped_on_page = parse_spotify_items(page.get('items', []))
            tracks.extend(parsed)
            skipped += skipped_on_page
            if on_page:
                processed = len(tracks) + skipped
                total = page.get('total')
                on_page(processed, max(total, processed) if isinstance(total, int) else None)
        return tracks, skipped

    async def liked_songs(self):
        tracks, skipped = await self.read_liked_songs()
        await self.enrich_liked_songs(tracks)
        return tracks, skipped

    async def optional_metadata(self, path, ids=None):
        try:
            response = await self.get(path, params={'ids': ','.join(ids)} if ids else None, retry_rate_limit=False)
            data = response.json() if response.status_code == 200 else {}
            return response.status_code, data if isinstance(data, dict) else {}
        except (httpx.HTTPError, SpotifyError, ValueError):
            return None, {}

    async def enrich_liked_songs(self, tracks, *, on_progress=None, on_tracks=None):
        artists, recordings = defaultdict(list), defaultdict(list)
        for track in tracks:
            if not track.genres and (artist_id := spotify_id(track.spotify_artist_id)):
                artists[artist_id].append(track)
            if track.bpm is None and (track_id := spotify_id(track.spotify_id)):
                recordings[track_id].append(track)

        # If the batch endpoint is unavailable, check artists shared by more tracks first.
        artist_ids = sorted(artists, key=lambda artist_id: -len(artists[artist_id]))
        track_ids = list(recordings)
        total = len(artist_ids) + len(track_ids)
        if on_progress:
            on_progress(0, total)

        async def apply_metadata(values, groups, field, scanned):
            changed = []
            for identity, value in values.items():
                if value:
                    for track in groups.get(identity, ()):
                        setattr(track, field, value)
                        changed.append(track)
            if changed and on_tracks:
                await on_tracks(changed)
            if on_progress:
                on_progress(scanned, total)

        rate_limit_warning = 'Spotify paused genre and BPM lookups. The tracks and available metadata were saved.'
        for offset in range(0, len(artist_ids), 50):
            ids = artist_ids[offset:offset+50]
            status, data = await self.optional_metadata('artists', ids)
            if status == 429:
                return rate_limit_warning
            if status in (403, 404):
                # Development Mode can expose only individual artist lookups.
                for position, artist_id in enumerate(artist_ids[offset:], start=offset+1):
                    status, artist = await self.optional_metadata('artists/'+artist_id)
                    if status == 429:
                        return rate_limit_warning
                    if status == 404:
                        await apply_metadata({}, artists, 'genres', position)
                        continue
                    if status != 200 or 'genres' not in artist:
                        break
                    await apply_metadata({artist_id: genre_tags(artist.get('genres'))}, artists, 'genres', position)
                break
            if status != 200:
                break
            genres = {a['id']: genre_tags(a.get('genres')) for a in data.get('artists') or [] if a and a.get('id')}
            await apply_metadata(genres, artists, 'genres', offset+len(ids))
        if on_progress:
            on_progress(len(artist_ids), total)
        for offset in range(0, len(track_ids), 100):
            ids = track_ids[offset:offset+100]
            status, data = await self.optional_metadata('audio-features', ids)
            if status == 429:
                return rate_limit_warning
            if status != 200:
                break
            bpms = {f['id']: tempo(f.get('tempo')) for f in data.get('audio_features') or [] if f and f.get('id')}
            await apply_metadata(bpms, recordings, 'bpm', len(artist_ids)+offset+len(ids))
        if on_progress:
            on_progress(total, total)

    def disconnect(self):
        self.tokens = {}
        self._connection_revision += 1
        self.token_path.unlink(missing_ok=True)
