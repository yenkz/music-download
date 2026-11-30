import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
from urllib.parse import urlencode, urlparse

import httpx

from .importers import parse_spotify_items
from .models import spotify_id


class SpotifyError(Exception):
    pass


class Spotify:
    def __init__(self, config, client):
        self.config, self.client = config, client
        self.token_path = config.data_dir / 'spotify-token.json'
        self.tokens = json.loads(self.token_path.read_text()) if self.token_path.exists() else {}
        self.pending = {}
        self.lock = asyncio.Lock()

    def start_auth(self):
        if not self.config.spotify_client_id:
            raise SpotifyError('Set SPOTIFY_CLIENT_ID in .env, then restart the app. No client secret is needed.')
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if now - v['created'] < 600}
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        self.pending[state] = {'verifier': verifier, 'created': now}
        return state, 'https://accounts.spotify.com/authorize?' + urlencode({
            'client_id': self.config.spotify_client_id, 'response_type': 'code',
            'redirect_uri': self.config.spotify_redirect_uri, 'scope': 'playlist-read-private playlist-read-collaborative',
            'state': state, 'code_challenge_method': 'S256', 'code_challenge': challenge})

    async def callback(self, code, state, cookie):
        pending = self.pending.pop(state, None)
        if not pending or not cookie or not secrets.compare_digest(cookie, state) or time.time() - pending['created'] > 600:
            raise SpotifyError('Spotify login expired or state was invalid. Connect again from the app.')
        await self.token_request({'grant_type': 'authorization_code', 'code': code,
            'redirect_uri': self.config.spotify_redirect_uri, 'code_verifier': pending['verifier']})

    async def token_request(self, values):
        response = await self.client.post('https://accounts.spotify.com/api/token', data={'client_id': self.config.spotify_client_id, **values})
        if response.status_code != 200:
            raise SpotifyError('Spotify authentication failed. Check your Client ID and exact redirect URI, then reconnect.')
        result = response.json()
        self.tokens = {**self.tokens, **result, 'expires_at': time.time() + result['expires_in'] - 60}
        temporary = self.token_path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as file:
            json.dump(self.tokens, file)
        temporary.replace(self.token_path)

    async def access_token(self):
        async with self.lock:
            if not self.tokens:
                raise SpotifyError('Connect Spotify first, or import an Exportify CSV.')
            if time.time() >= self.tokens.get('expires_at', 0):
                await self.token_request({'grant_type': 'refresh_token', 'refresh_token': self.tokens['refresh_token']})
            return self.tokens['access_token']

    async def get(self, path, params=None):
        url = path if path.startswith('https://') else 'https://api.spotify.com/v1/' + path
        if urlparse(url).netloc != 'api.spotify.com':
            raise SpotifyError('Unexpected Spotify pagination URL.')
        for attempt in range(4):
            response = await self.client.get(url, params=params, headers={'Authorization': 'Bearer '+await self.access_token()})
            if response.status_code == 429:
                wait = min(60, max(1, int(response.headers.get('Retry-After', '5'))))
                if attempt == 3:
                    raise SpotifyError(f'Spotify rate limit reached. Try again in {wait} seconds.')
                await asyncio.sleep(wait)
                continue
            if response.status_code == 401 and attempt == 0:
                self.tokens['expires_at'] = 0
                continue
            return response

    async def paginated(self, path):
        items = []
        while path:
            response = await self.get(path)
            if response.status_code != 200:
                self.raise_api_error(response)
            data = response.json()
            items.extend(data.get('items', []))
            path = data.get('next')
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

    def disconnect(self):
        self.tokens = {}
        self.token_path.unlink(missing_ok=True)
