import asyncio
import logging

import httpx

from .spotify import SpotifyError


log = logging.getLogger(__name__)
METADATA_TIME_LIMIT = 60


class LikedSongsImport:
    def __init__(self, spotify, db, on_import):
        self.spotify = spotify
        self.db = db
        self.on_import = on_import
        self.task = None
        self.progress = self.initial_status('idle')

    @staticmethod
    def initial_status(phase):
        return {'phase': phase, 'processed': 0, 'total': None, 'result': None, 'error': None, 'warning': None}

    @property
    def running(self):
        return self.task is not None and not self.task.done()

    def status(self):
        return dict(self.progress)

    def start(self):
        if not self.running:
            self.spotify.require_liked_songs_access()
            self.progress = self.initial_status('reading')
            self.task = asyncio.create_task(self.run())
        return self.status()

    async def stop(self):
        if self.running:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def report_progress(self, processed, total):
        self.progress.update(processed=processed, total=total)

    async def write(self, operation, *args):
        # A cancellation can stop network work, but a SQLite transaction should finish.
        write = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(write)
        except asyncio.CancelledError:
            await asyncio.gather(write, return_exceptions=True)
            raise

    async def save_metadata(self, tracks):
        await self.write(self.db.enrich_spotify_tracks, tracks)

    async def run(self):
        try:
            tracks, skipped = await self.spotify.read_liked_songs(self.report_progress)
            self.progress['phase'] = 'saving'
            result = await self.write(self.db.import_playlist, 'Liked Songs', 'spotify:liked-songs', 'spotify', tracks, skipped)
            self.on_import()
        except SpotifyError as exc:
            self.progress.update(phase='error', error=str(exc))
            return
        except httpx.HTTPError:
            self.progress.update(phase='error', error='Could not reach Spotify. Check your connection and try importing again.')
            return
        except Exception as exc:
            log.warning('Liked Songs import failed: %s', type(exc).__name__)
            self.progress.update(phase='error', error='Could not save Liked Songs. Try the import again or use a CSV export.')
            return

        self.progress.update(phase='enriching', processed=0, total=None, result=result)
        try:
            async with asyncio.timeout(METADATA_TIME_LIMIT):
                warning = await self.spotify.enrich_liked_songs(tracks, on_progress=self.report_progress, on_tracks=self.save_metadata)
        except TimeoutError:
            warning = 'Spotify metadata lookup timed out. Your tracks and the metadata received so far were saved.'
        except Exception as exc:
            log.warning('Liked Songs metadata lookup failed: %s', type(exc).__name__)
            warning = 'Some genre or BPM data could not be saved. Your Liked Songs import is available.'
        self.progress.update(phase='complete', warning=warning)
