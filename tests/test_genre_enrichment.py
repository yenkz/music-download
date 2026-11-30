import asyncio
import gzip
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app.config import Config
from app.db import Database
from app.genre_catalog import CATALOG_NAME, build_catalog
from app.genre_enrichment import GenreEnrichment, local_matches
from app.models import Track


class GenreEnrichmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_ui_import_queues_and_applies_all_catalog_sources_in_background(self):
        from app.main import create_app

        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            (path / 'tracks.csv').write_text('isrc,title,mix,duration_ms,genre_id,subgenre_id,bpm\n'
                                              'USAAA2300001,Club Song,Extended Mix,300000,1,1,127\n')
            (path / 'genres.csv').write_text('genre_id,genre_name\n1,House\n')
            (path / 'subgenres.csv').write_text('subgenre_id,subgenre_name\n1,Deep House\n')
            (path / 'bandcamp.csv').write_text('title,artist,isrc,style\nIndependent,Fixture,USAAA2300002,Trance\n')
            (path / 'labels.json').write_text(json.dumps({'list': [{'id': 'g', 'name': 'Disco'}]}))
            with gzip.open(path / 'artists.gz', 'wt') as stream:
                stream.write(json.dumps({'name': 'Local Artist', 'g': [['g', 4]]}) + '\n')
            with gzip.open(path / 'masters.gz', 'wt') as stream:
                stream.write('<masters><master id="1"><title>Release</title><year>2023</year>'
                             '<artists><artist><name>Fixture</name></artist></artists>'
                             '<styles><style>Minimal</style></styles></master></masters>')
            build_catalog(path / CATALOG_NAME, (path / 'tracks.csv', path / 'genres.csv', path / 'subgenres.csv'),
                          path / 'masters.gz', (path / 'artists.gz', path / 'labels.json'), (path / 'bandcamp.csv',))
            config = Config(path, [], 'http://localhost:5030', '', '', '')
            app = create_app(config, start_worker=False)
            started, release = threading.Event(), threading.Event()

            def wait_for_release(catalog, tracks):
                started.set()
                if not release.wait(5):
                    raise TimeoutError('Catalog lookup was not released')
                return local_matches(catalog, tracks)

            with patch('app.genre_enrichment.local_matches', side_effect=wait_for_release):
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                                 headers={'X-Local-Request': '1'}) as client:
                        try:
                            csv = ('title,artist,album,year,duration_ms,isrc\n'
                                   'Club Song - Extended Mix,Fixture,,2023,300100,US-AAA-23-00001\n'
                                   'Independent,Fixture,,2023,200000,USAAA2300002\n'
                                   'Release Song,Fixture,Release,2023,200000,\n'
                                   'Artist Song,Local Artist,,2023,200000,\n'
                                   'Club Song - Extended Mix,Fixture,,2023,190000,USAAA2300003\n')
                            response = await asyncio.wait_for(client.post('/api/import/csv',
                                files={'files': ('enrichment.csv', csv)}), timeout=3)
                            result = response.json()['results'][0]
                            playlist = result['playlist_id']
                            self.assertEqual(result['new'], 5)
                            self.assertTrue(await asyncio.to_thread(started.wait, 2))
                            status = (await client.get('/api/status')).json()['genre_jobs'][str(playlist)]
                            self.assertEqual(status['phase'], 'running')
                        finally:
                            release.set()
                        async with asyncio.timeout(3):
                            while (status := (await client.get('/api/status')).json()['genre_jobs'][str(playlist)])['phase'] == 'running':
                                await asyncio.sleep(.01)
                        self.assertEqual((status['phase'], status['updated']), ('complete', 4))
                        choices = (await client.get('/api/filter-choices/genre',
                                   params={'playlist_id': playlist})).json()
                        self.assertEqual({tag['name'] for tag in choices},
                                         {'House', 'Deep House', 'Trance', 'Minimal', 'Disco'})
                        filtered = (await client.get('/api/tracks', params={
                            'playlist_id': playlist, 'genre': 'Deep House', 'bpm_from': 126, 'bpm_to': 128})).json()
                        self.assertEqual(filtered['total'], 1)
                        self.assertEqual(filtered['items'][0]['bpm'], 127)

    def test_interrupted_jobs_resume_and_stale_jobs_cannot_write(self):
        with tempfile.TemporaryDirectory() as work:
            db = Database(Path(work) / 'library.sqlite3')
            first = Track('First', ['Artist'], duration_ms=200000)
            second = Track('Second', ['Artist'], duration_ms=200000)
            playlist = db.import_playlist('Test', 'test', 'csv', [first])['playlist_id']
            job = db.claim_genre_job()
            db.recover_genre_jobs()
            self.assertEqual(db.claim_genre_job(), job)
            db.import_playlist('Test', 'test', 'csv', [second])
            self.assertFalse(db.save_genre_job(job, [(1, ['Techno'], 130)], phase='complete'))
            new_job = db.claim_genre_job()
            self.assertNotEqual(new_job, job)
            db.save_genre_job(new_job, [(1, ['Techno'], 130), (2, ['House'], 125)], phase='complete')
            self.assertEqual(db.get_track(1)['genres'], [])
            self.assertEqual(db.get_track(2)['genres'], ['House'])
            self.assertEqual(db.genre_jobs()[playlist]['updated'], 1)

    async def test_online_providers_only_fill_gaps_and_keep_partial_results(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            build_catalog(path / CATALOG_NAME)
            config = Config(path, [], 'http://localhost:5030', '', '', '', 'fixture-token', 'us', True)
            db = Database(path / 'library.sqlite3')
            playlist = db.import_playlist('Live', 'live', 'csv', [
                Track('One', ['Artist'], isrc='USAAA2300001'),
                Track('Two', ['Artist'], isrc='USAAA2300002'),
                Track('Three', ['Artist'], isrc='USAAA2300003', genres=['Tech House']),
                Track('Four', ['Artist'], isrc='USAAA2300004'),
            ])['playlist_id']
            requests = []

            def provider(request):
                requests.append(request)
                if request.url.host == 'api.music.apple.com':
                    self.assertEqual(request.headers['Authorization'], 'Bearer fixture-token')
                    self.assertEqual(request.url.params['filter[isrc]'], 'USAAA2300001,USAAA2300002,USAAA2300004')
                    return httpx.Response(200, json={'data': [
                        {'attributes': {'isrc': 'USAAA2300001', 'genreNames': ['Music', 'Dance']}}]})
                self.assertNotIn('Authorization', request.headers)
                if request.url.path == '/track/isrc:USAAA2300002':
                    return httpx.Response(200, json={'isrc': 'USAAA2300002', 'album': {'id': 42}})
                if request.url.path == '/album/42':
                    return httpx.Response(200, json={'genres': {'data': [{'name': 'Electronic'}]}})
                return httpx.Response(429)

            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
                worker = GenreEnrichment(config, db, client)
                await worker.process(db.claim_genre_job())
            self.assertEqual(len(requests), 4)
            self.assertEqual([db.get_track(track_id)['genres'] for track_id in (1, 2, 3, 4)],
                             [['Dance'], ['Electronic'], ['Tech House'], []])
            self.assertEqual(db.genre_jobs()[playlist]['updated'], 2)
            self.assertEqual(db.genre_jobs()[playlist]['warning'], 'Deezer lookup paused.')
