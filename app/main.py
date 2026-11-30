import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, PositiveInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import Config
from .db import Database
from .importers import parse_csv
from .library import scan_library
from .service import QueueService
from .slskd import Slskd
from .spotify import Spotify, SpotifyError


class SettingsInput(BaseModel):
    quality: Literal['flac_mp3', 'mp3', 'any'] = 'flac_mp3'
    min_bitrate: int = Field(320, ge=0, le=320)
    duration_tolerance: int = Field(5, ge=1, le=30)
    search_seconds: int = Field(15, ge=5, le=60)
    search_workers: int = Field(2, ge=1, le=2)
    max_inflight: int = Field(40, ge=1, le=200)
    auto_download: bool = False


class QueueInput(BaseModel):
    playlist_id: int | None = None
    retry: bool = False
    track_ids: list[PositiveInt] | None = Field(default=None, max_length=50000)


class TrackSelectionInput(BaseModel):
    track_ids: list[PositiveInt] = Field(default_factory=list, max_length=50000)
    artists: list[str] = Field(default_factory=list, max_length=10000)
    playlist_id: int | None = None


class PlaylistInput(BaseModel):
    url: str = Field(min_length=1, max_length=1000)


class CandidateInput(BaseModel):
    index: int = Field(ge=0, le=29)


STATIC = Path(__file__).parent / 'static'


def create_app(config=None, start_worker=True):
    config = config or Config.from_env()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.chmod(0o700)
    db = Database(config.data_dir / 'library.sqlite3')
    client = httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    slskd, spotify = Slskd(config, client), Spotify(config, client)
    service = QueueService(db, slskd)
    scan_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            service.start()
        yield
        await service.stop()
        await client.aclose()

    app = FastAPI(title='Playlist Bridge', lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.db, app.state.service, app.state.spotify, app.state.slskd = db, service, spotify, slskd
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['localhost', '127.0.0.1', '[::1]'])

    @app.middleware('http')
    async def local_requests(request, call_next):
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and request.headers.get('X-Local-Request') != '1':
            return JSONResponse({'detail': 'Use the local app to make changes.'}, status_code=403)
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'"
        if request.url.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=400)

    @app.exception_handler(SpotifyError)
    async def spotify_error(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=400)

    @app.exception_handler(httpx.HTTPError)
    async def connection_error(request, exc):
        return JSONResponse({'detail': 'Could not reach the service. Check your internet connection and whether slskd is running.'}, status_code=502)

    @app.get('/')
    async def index():
        return FileResponse(STATIC / 'index.html')

    @app.get('/api/health')
    async def health():
        return {'ok': True}

    @app.get('/api/status')
    async def status():
        return db.summary() | {'settings': db.settings(), 'spotify': {'configured': bool(config.spotify_client_id),
            'connected': bool(spotify.tokens), 'redirect_uri': config.spotify_redirect_uri},
            'slskd_configured': bool(config.slskd_api_key), 'queue_error': service.last_error,
            'music_dirs': [str(p) for p in config.music_dirs]}

    @app.get('/api/slskd/status')
    async def slskd_status():
        try:
            return {'reachable': True, 'session': await slskd.status()}
        except Exception:
            return {'reachable': False, 'message': 'Start Docker Desktop and docker compose up -d. Check Soulseek credentials in .env and the slskd logs.'}

    @app.get('/api/tracks')
    async def tracks(playlist_id: int | None = None, status: str | None = None, query: str = '', limit: int = 100, offset: int = 0):
        return db.library(playlist_id, status, query, min(200, max(1, limit)), max(0, offset))

    @app.get('/api/artists')
    async def artists(playlist_id: int | None = None):
        return db.artists(playlist_id)

    @app.post('/api/tracks/selection')
    async def selected_tracks(body: TrackSelectionInput):
        return {'items': db.selected_tracks(body.track_ids, body.artists, body.playlist_id)}

    @app.post('/api/import/csv')
    async def import_csv(files: list[UploadFile] = File(...), name: str = Form('')):
        results = []
        if len(files) > 100:
            raise ValueError('Import up to 100 CSV files at a time.')
        for file in files:
            try:
                data = await file.read(20 * 1024 * 1024 + 1)
                if len(data) > 20 * 1024 * 1024:
                    raise ValueError('CSV exceeds 20 MB.')
                parsed, skipped = parse_csv(data)
                playlist_name = name.strip() if name.strip() and len(files) == 1 else Path(file.filename or 'Playlist.csv').stem
                key = 'csv:'+hashlib.sha256(playlist_name.encode()).hexdigest()
                result = await asyncio.to_thread(db.import_playlist, playlist_name, key, 'csv', parsed, skipped)
                results.append(result)
            except ValueError as exc:
                results.append({'name': file.filename, 'error': str(exc)})
            finally:
                await file.close()
        return {'results': results}

    @app.post('/api/import/spotify')
    async def import_spotify(body: PlaylistInput):
        identity, name, parsed, skipped = await spotify.playlist(body.url)
        return await asyncio.to_thread(db.import_playlist, name, 'spotify:'+identity, 'spotify', parsed, skipped)

    @app.post('/api/spotify/connect')
    async def connect_spotify():
        state, url = spotify.start_auth()
        response = JSONResponse({'url': url})
        response.set_cookie('spotify_state', state, httponly=True, samesite='lax', max_age=600, path='/api/spotify/callback')
        return response

    @app.get('/api/spotify/callback')
    async def callback(request: Request, state: str = '', code: str = '', error: str = ''):
        if error:
            response = RedirectResponse('/?spotify=denied')
        else:
            try:
                await spotify.callback(code, state, request.cookies.get('spotify_state'))
                response = RedirectResponse('/?spotify=connected')
            except SpotifyError:
                response = RedirectResponse('/?spotify=failed')
        response.delete_cookie('spotify_state', path='/api/spotify/callback')
        return response

    @app.post('/api/spotify/disconnect')
    async def disconnect_spotify():
        spotify.disconnect()
        return {'ok': True}

    @app.get('/api/spotify/playlists')
    async def spotify_playlists():
        return await spotify.playlists()

    @app.put('/api/settings')
    async def settings(body: SettingsInput):
        db.set_settings(body.model_dump())
        return db.settings()

    @app.post('/api/queue')
    async def queue(body: QueueInput):
        return {'queued': db.queue(body.playlist_id, body.retry, body.track_ids)}

    @app.post('/api/queue/pause')
    async def pause():
        db.set_settings({'queue_running': False})
        return {'ok': True}

    @app.post('/api/queue/resume')
    async def resume():
        db.set_settings({'queue_running': True})
        return {'ok': True}

    @app.post('/api/tracks/{track_id}/download')
    async def download(track_id: int, body: CandidateInput):
        return await service.submit(track_id, body.index)

    @app.post('/api/tracks/{track_id}/retry')
    async def retry(track_id: int):
        if not db.claim(track_id, ['not_found', 'failed', 'review', 'skipped'], 'pending'):
            raise ValueError('Only tracks awaiting review, missing, failed, or skipped can be searched again.')
        db.update(track_id, error=None, batch_id=None, selected=None, progress=0)
        db.set_settings({'queue_running': True})
        return {'ok': True}

    @app.post('/api/tracks/{track_id}/skip')
    async def skip(track_id: int):
        if not db.claim(track_id, ['ready', 'pending', 'review', 'not_found', 'failed'], 'skipped'):
            raise ValueError('This track cannot be skipped while searching or transferring.')
        return {'ok': True}

    @app.post('/api/library/scan')
    async def scan():
        if scan_lock.locked():
            raise ValueError('A library scan is already running.')
        async with scan_lock:
            # Prevent a local match from racing with a new search claim.
            was_running = db.settings()['queue_running']
            db.set_settings({'queue_running': False})
            try:
                return await asyncio.to_thread(scan_library, db, config.music_dirs)
            finally:
                if was_running:
                    db.set_settings({'queue_running': True})

    app.mount('/static', StaticFiles(directory=STATIC), name='static')
    return app


app = create_app()
