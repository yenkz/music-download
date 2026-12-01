import asyncio
import hashlib
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, PositiveInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import Config
from .db import Database
from .genre_enrichment import GenreEnrichment
from .importers import parse_csv
from .library import SCAN_INTERVAL, completion_target, location_state, scan_library
from .liked_import import LikedSongsImport
from .models import TrackScope
from .service import QueueService
from .slskd import Slskd
from .spotify import Spotify, SpotifyError


class SettingsInput(BaseModel):
    quality: Literal['flac_mp3', 'mp3', 'any'] = 'flac_mp3'
    min_bitrate: int = Field(320, ge=0, le=320)
    duration_tolerance: int = Field(5, ge=1, le=30)
    search_seconds: int = Field(15, ge=5, le=60)
    search_workers: int = Field(2, ge=1, le=2)
    fast_search: bool = False
    max_inflight: int = Field(40, ge=1, le=200)
    peer_slot_target: int = Field(0, ge=0, le=200)
    auto_download: bool = False


class BulkInput(TrackScope):
    track_ids: list[PositiveInt] | None = Field(default=None, max_length=50000)


class BulkPreparation(BulkInput):
    download_directly: bool = False


class QueueInput(BulkInput):
    retry: bool = False
    review_only: bool = False


class LibraryInput(TrackScope):
    limit: int = 100
    offset: int = 0
    compact: bool = False


class BulkConfirmation(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    approve_remaining: bool = False


class TrackSelectionInput(BaseModel):
    track_ids: list[PositiveInt] = Field(default_factory=list, max_length=50000)
    artists: list[str] = Field(default_factory=list, max_length=10000)
    playlist_id: int | None = None


class PlaylistInput(BaseModel):
    url: str = Field(min_length=1, max_length=1000)


class CandidateInput(BaseModel):
    index: int = Field(ge=0, le=29)
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')


class SearchInput(BaseModel):
    query: str = Field(max_length=500)


class SpotifyConnection(BaseModel):
    import_liked_songs: bool = False


STATIC = Path(__file__).parent / 'static'
log = logging.getLogger(__name__)


def library_shell():
    html = (STATIC / 'index.html').read_text(encoding='utf-8')
    for asset in ('style.css', 'app.js'):
        version = hashlib.sha256((STATIC / asset).read_bytes()).hexdigest()[:12]
        html = html.replace(f'"/static/{asset}"', f'"/static/{asset}?v={version}"')
    return html


def create_app(config=None, start_worker=True):
    config = config or Config.from_env()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.chmod(0o700)
    db = Database(config.data_dir / 'library.sqlite3')
    client = httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
    slskd, spotify = Slskd(config, client), Spotify(config, client)
    service = QueueService(db, slskd, download_slots=config.slskd_download_slots,
                           downloads_dir=config.downloads_dir, completion_dir=config.completion_dir)
    genre_enrichment = GenreEnrichment(config, db, client)
    liked_import = LikedSongsImport(spotify, db, genre_enrichment.notify)
    scan_lock = asyncio.Lock()
    music_roots = list(dict.fromkeys([*config.music_dirs, *([config.downloads_dir] if config.downloads_dir else [])]))
    liked_import_lock = asyncio.Lock()
    index_html = library_shell()

    async def perform_scan():
        async with scan_lock:
            worker = asyncio.create_task(asyncio.to_thread(scan_library, db, music_roots))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise
            finally:
                service.wake()

    async def scan_periodically():
        while True:
            try:
                await perform_scan()
            except Exception as exc:
                log.warning('Could not scan local music: %s', type(exc).__name__)
            await asyncio.sleep(SCAN_INTERVAL)

    @asynccontextmanager
    async def lifespan(app):
        scanner = None
        if start_worker:
            service.start()
            scanner = asyncio.create_task(scan_periodically())
        genre_enrichment.start()
        try:
            yield
        finally:
            if scanner:
                scanner.cancel()
                await asyncio.gather(scanner, return_exceptions=True)
            await liked_import.stop()
            await genre_enrichment.stop()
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
        return HTMLResponse(index_html, headers={'Cache-Control': 'no-cache'})

    @app.get('/api/health')
    async def health():
        return {'ok': True}

    @app.get('/api/status')
    async def status():
        summary = await asyncio.to_thread(db.summary)
        return summary | {'settings': db.settings(), 'transfer_slots': service.slot_usage(summary['counts']),
            'genre_jobs': db.genre_jobs(), 'spotify': {'configured': bool(config.spotify_client_id),
            'connected': bool(spotify.tokens), 'liked_songs_access': spotify.can_read_liked_songs,
            'liked_songs_import': liked_import.status(), 'redirect_uri': config.spotify_redirect_uri},
            'slskd_configured': bool(config.slskd_api_key), 'queue_error': service.last_error,
            'music_dirs': [str(p) for p in music_roots]}

    @app.get('/api/slskd/status')
    async def slskd_status():
        try:
            return {'reachable': True, 'session': await app.state.slskd.status()}
        except Exception:
            return {'reachable': False, 'message': 'Start Docker Desktop and docker compose up -d. Check Soulseek credentials in .env and the slskd logs.'}

    @app.get('/api/tracks')
    async def tracks(scope: Annotated[LibraryInput, Query()]):
        return await asyncio.to_thread(db.library, scope=scope, limit=min(200, max(1, scope.limit)),
                                       offset=max(0, scope.offset), compact=scope.compact)

    @app.get('/api/artists')
    async def artists(playlist_id: int | None = None):
        return db.artists(playlist_id)

    @app.get('/api/filter-choices/{kind}')
    async def filter_choices(kind: Literal['artist', 'genre'], playlist_id: PositiveInt | None = None, query: str = ''):
        return await asyncio.to_thread(db.filter_choices, kind, playlist_id, query[:200])

    @app.get('/api/tracks/{track_id}')
    async def track_details(track_id: PositiveInt):
        track = db.get_track(track_id)
        if track is None:
            raise ValueError('This track is no longer available.')
        return service.transfer_details(track)

    @app.post('/api/tracks/selection')
    async def selected_tracks(body: TrackSelectionInput):
        return {'items': db.selected_tracks(body.track_ids, body.artists, body.playlist_id)}

    async def save_playlist(name, source_key, source, parsed, skipped):
        result = await asyncio.to_thread(db.import_playlist, name, source_key, source, parsed, skipped)
        genre_enrichment.notify()
        return result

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
                result = await save_playlist(playlist_name, key, 'csv', parsed, skipped)
                results.append(result)
            except ValueError as exc:
                results.append({'name': file.filename, 'error': str(exc)})
            finally:
                await file.close()
        return {'results': results}

    @app.post('/api/import/spotify')
    async def import_spotify(body: PlaylistInput):
        identity, name, parsed, skipped = await spotify.playlist(body.url)
        return await save_playlist(name, 'spotify:'+identity, 'spotify', parsed, skipped)

    @app.post('/api/playlists/{playlist_id}/metadata')
    async def import_playlist_metadata(playlist_id: PositiveInt, file: UploadFile = File(...)):
        try:
            data = await file.read(20 * 1024 * 1024 + 1)
            if len(data) > 20 * 1024 * 1024:
                raise ValueError('CSV exceeds 20 MB.')
            parsed, _ = await asyncio.to_thread(parse_csv, data)
            updated = await asyncio.to_thread(db.enrich_spotify_tracks, parsed, playlist_id)
            return {'updated': updated}
        finally:
            await file.close()

    @app.post('/api/import/spotify/liked-songs')
    async def import_liked_songs():
        if liked_import_lock.locked() or liked_import.running:
            raise ValueError('Liked Songs is already importing.')
        async with liked_import_lock:
            parsed, skipped = await spotify.liked_songs()
            return await save_playlist('Liked Songs', 'spotify:liked-songs', 'spotify', parsed, skipped)

    @app.post('/api/import/spotify/liked-songs/start', status_code=202)
    async def start_liked_songs_import():
        if liked_import_lock.locked():
            raise ValueError('Liked Songs is already importing.')
        return liked_import.start()

    @app.post('/api/spotify/connect')
    async def connect_spotify(body: SpotifyConnection | None = None):
        state, url = spotify.start_auth(import_liked_songs=bool(body and body.import_liked_songs))
        response = JSONResponse({'url': url})
        response.set_cookie('spotify_state', state, httponly=True, samesite='lax', max_age=600, path='/api/spotify/callback')
        return response

    @app.get('/api/spotify/callback')
    async def callback(request: Request, state: str = '', code: str = '', error: str = ''):
        if error:
            response = RedirectResponse('/?spotify=denied')
        else:
            try:
                import_liked = await spotify.callback(code, state, request.cookies.get('spotify_state'))
                if import_liked and spotify.can_read_liked_songs and not liked_import_lock.locked():
                    liked_import.start()
                    response = RedirectResponse('/?spotify=liked')
                else:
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
        await asyncio.to_thread(db.set_settings, body.model_dump())
        service.wake()
        return db.settings()

    @app.post('/api/queue')
    async def queue(body: QueueInput):
        count = await asyncio.to_thread(db.queue, retry=body.retry, track_ids=body.track_ids, scope=body, review_only=body.review_only)
        service.wake()
        return {'queued': count}

    @app.post('/api/bulk')
    async def prepare_bulk(body: BulkPreparation):
        batch = await asyncio.to_thread(db.prepare_bulk, body, body.track_ids, download_directly=body.download_directly)
        service.wake()
        return batch

    @app.post('/api/bulk/count')
    async def count_bulk(body: BulkInput):
        return {'downloadable': await asyncio.to_thread(db.bulk_count, body, body.track_ids)}

    @app.get('/api/bulk/{batch_id}')
    async def bulk_plan(batch_id: PositiveInt, limit: int = 25, offset: int = 0, attention: bool = False):
        return await asyncio.to_thread(db.bulk_plan, batch_id, min(100, max(1, limit)), max(0, offset), attention=attention)

    @app.post('/api/bulk/{batch_id}/confirm')
    async def confirm_bulk(batch_id: PositiveInt, body: BulkConfirmation):
        queued = await asyncio.to_thread(db.confirm_bulk, batch_id, body.revision, approve_remaining=body.approve_remaining)
        service.wake()
        return {'queued': queued}

    @app.post('/api/bulk/{batch_id}/cancel')
    async def cancel_bulk(batch_id: PositiveInt):
        await asyncio.to_thread(db.cancel_bulk, batch_id)
        return {'ok': True}

    @app.post('/api/queue/pause')
    async def pause():
        db.set_settings({'queue_running': False, 'queue_paused': True})
        return {'ok': True}

    @app.post('/api/queue/resume')
    async def resume():
        db.set_settings({'queue_running': True, 'queue_paused': False})
        service.wake()
        return {'ok': True}

    @app.post('/api/tracks/{track_id}/download', status_code=202)
    async def download(track_id: PositiveInt, body: CandidateInput):
        return await service.submit(track_id, body.index, body.revision)

    @app.post('/api/tracks/{track_id}/reconcile')
    async def reconcile_transfer(track_id: PositiveInt):
        return await service.recheck(track_id)

    @app.post('/api/tracks/{track_id}/retry')
    async def retry(track_id: PositiveInt, body: SearchInput | None = None):
        if not db.request_search(track_id, body.query.strip() if body else None):
            raise ValueError('This track is already prioritized, searching, transferring, held for a transfer check, or collected.')
        service.wake()
        return {'ok': True}

    @app.post('/api/tracks/{track_id}/replace')
    async def replace(track_id: PositiveInt):
        track = db.get_track(track_id)
        if not track or track['collection_state'] != 'missing':
            raise ValueError('A replacement can only be searched for when the local file is missing.')
        previous = track['local_path']
        roots = [root.resolve() for root in music_roots]
        path = Path(previous) if previous else None
        if not path and track['download_transfer_id'] and config.downloads_dir and config.completion_dir:
            target = await asyncio.to_thread(completion_target, config.downloads_dir.resolve(), config.completion_dir,
                                             track['download_transfer_id'])
            if target:
                path = target[0]
        if path:
            if await asyncio.to_thread(location_state, path, roots) != 'missing':
                raise ValueError('The file or its music folder changed. Scan local music to refresh its status.')
        elif not roots or not all(root.is_dir() for root in roots):
            raise ValueError('A music folder is unavailable. Reconnect it and scan again.')
        if not db.request_search(track_id, replacement=True, previous_path=previous):
            raise ValueError('The local file changed. Refresh the track before searching for a replacement.')
        service.wake()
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
        service.dispatch_paused = True
        try:
            return await perform_scan()
        finally:
            service.dispatch_paused = False
            service.wake()

    app.mount('/static', StaticFiles(directory=STATIC), name='static')
    return app


app = create_app()
