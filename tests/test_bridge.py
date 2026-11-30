import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.config import Config
from app.db import Database, DEFAULT_SETTINGS
from app.importers import parse_csv, parse_spotify_items
from app.library import scan_library
from app.matching import rank_candidates
from app.models import Track
from app.service import QueueService
from app.slskd import Slskd, SubmissionRejected, transfer_status
from app.spotify import Spotify, SpotifyError


def configuration(root):
    return Config(Path(root)/'data', [Path(root)/'music'], 'http://slskd:5030', 'test-key-0123456789012345',
                  'test-client', 'http://127.0.0.1:8765/api/spotify/callback')


def track_dict():
    return {'title':'Example Song', 'artists':['Example Artist'], 'duration_ms':180000}


def responses(format='flac', bitrate=900, length=180, title='Example Song', artist='Example Artist'):
    return [{'username':'peer', 'hasFreeUploadSlot':True, 'queueLength':0, 'uploadSpeed':100000,
             'files':[{'filename':rf'Music\{artist}\{title}.{format}', 'size':15000000,
                       'bitRate':bitrate, 'length':length}]}]


class ImportTests(unittest.TestCase):
    def test_exportify_unicode_quotes_and_multiple_artists(self):
        tracks, skipped = parse_csv('\ufeffTrack URI,Track Name,Artist Name(s),Album Name,Track Duration (ms),ISRC\nspotify:track:1111111111111111111111,"Hello, World",Björk; Artist,Album,180000,XXAAA2600001\nspotify:episode:1111111111111111111111,Podcast,Host,Show,180000,\n'.encode())
        self.assertEqual(tracks[0].title, 'Hello, World')
        self.assertEqual(tracks[0].artists, ['Björk', 'Artist'])
        self.assertEqual(tracks[0].spotify_id, '1'*22)
        self.assertEqual(skipped, 1)

    def test_plain_csv_and_invalid_columns(self):
        tracks, _ = parse_csv(b'title,artist,length\nSong,Artist,3:30\n')
        self.assertEqual(tracks[0].duration_ms, 210000)
        with self.assertRaises(ValueError):
            parse_csv(b'url\nhttps://example.com\n')

    def test_exportify_net_duration_header(self):
        tracks,skipped=parse_csv(b'Track URI,ISRC,Track Name,Album Name,Artist Name(s),Duration (ms)\nspotify:track:1111111111111111111111,XXAAA2600001,Song,Album,Artist,180000\n')
        self.assertEqual(tracks[0].duration_ms,180000)
        self.assertEqual(skipped,0)

    def test_new_and_old_spotify_response(self):
        item = {'type':'track', 'id':'1'*22, 'name':'Song', 'artists':[{'name':'Artist'}], 'duration_ms':1000}
        tracks, skipped = parse_spotify_items([{'item':item}, {'track':item}, {'item':None}, {'item':{'type':'episode'}}, {'is_local':True, 'item':item}])
        self.assertEqual(len(tracks), 2)
        self.assertEqual(skipped, 3)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.directory.name)/'db.sqlite3')
        self.song = Track('Example Song', ['Example Artist'], duration_ms=180000, spotify_id='1'*22, isrc='XXAAA2600001')

    def tearDown(self):
        self.directory.cleanup()

    def test_overlapping_playlists_queue_and_download_only_once(self):
        a = self.db.import_playlist('One', 'one', 'csv', [self.song, self.song])
        b = self.db.import_playlist('Two', 'two', 'csv', [self.song])
        self.assertEqual((a['new'],a['duplicates'],b['new'],b['duplicates']), (1,1,0,1))
        self.assertEqual(self.db.summary()['duplicates_saved'], 1)
        self.assertEqual(self.db.queue(a['playlist_id']), 1)
        self.assertEqual(self.db.queue(b['playlist_id']), 0)
        track = self.db.claim_next()
        self.db.update(track['id'], status='downloaded')
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.assertEqual(self.db.queue(retry=True), 0)

    def test_isrc_alias_metadata_and_distinct_versions(self):
        self.db.import_playlist('One','one','csv',[self.song])
        alternate = Track('Example Song',['Example Artist'],duration_ms=180500,spotify_id='2'*22,isrc=self.song.isrc)
        self.assertEqual(self.db.import_playlist('Two','two','spotify',[alternate])['new'],0)
        metadata = Track('EXAMPLE song',['Example Artist'],duration_ms=181000)
        self.assertEqual(self.db.import_playlist('Three','three','csv',[metadata])['new'],0)
        live = Track('Example Song - Live',['Example Artist'],duration_ms=180000)
        different = Track('Example Song',['Example Artist'],duration_ms=180000,isrc='XXAAA2600002')
        self.assertEqual(self.db.import_playlist('Four','four','csv',[live,different])['new'],2)
        self.assertEqual(self.db.summary()['total'],3)

    def test_restart_requeues_search_but_holds_submission(self):
        self.db.import_playlist('One','one','csv',[self.song,Track('Other',['Artist'],duration_ms=10000)])
        self.db.update(1,status='searching')
        self.db.update(2,status='submitting',batch_id='saved-batch')
        db = Database(self.db.path)
        db.recover_interrupted_searches()
        self.assertEqual(db.get_track(1)['status'],'pending')
        self.assertEqual(db.get_track(2)['status'],'submitting')
        self.assertEqual(db.queue(retry=True),0)

    def test_atomic_claim(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.queue()
        self.assertIsNotNone(self.db.claim_next())
        self.assertIsNone(self.db.claim_next())

    def test_artist_selection_is_exact_shared_and_playlist_scoped(self):
        collaboration = Track('Together', ['Björk', 'Guest'], duration_ms=180000)
        solo = [Track(f'Solo {i}', ['Björk'], duration_ms=180000) for i in range(55)]
        near_name = Track('Different artist', ['Björk Tribute'], duration_ms=180000)
        first = self.db.import_playlist('One', 'one', 'csv', [collaboration, *solo, near_name])
        self.db.import_playlist('Two', 'two', 'csv', [collaboration, Track('Guest solo', ['Guest'], duration_ms=180000)])
        counts = {a['name']: a['track_count'] for a in self.db.artists(first['playlist_id'])}
        self.assertEqual(counts, {'Björk': 56, 'Guest': 1, 'Björk Tribute': 1})
        selected = self.db.selected_tracks(artists=['Björk', 'Guest'], playlist_id=first['playlist_id'])
        self.assertEqual(len(selected), 56)
        self.assertEqual(len({t['id'] for t in selected}), 56)
        self.assertNotIn(near_name.title, [t['title'] for t in selected])
        self.assertEqual(len(self.db.selected_tracks(artists=['Björk', 'Guest'])), 57)
        self.assertEqual(self.db.selected_tracks(), [])
        self.assertEqual([t['id'] for t in self.db.selected_tracks([1, 1, 99999])], [1])

    def test_selected_queue_protects_other_tracks_and_active_transfers(self):
        states = ['ready', 'not_found', 'failed', 'skipped', 'review', 'pending', 'searching',
                  'submitting', 'queued', 'downloading', 'downloaded']
        tracks = [Track(f'Song {i}', ['Artist'], duration_ms=180000) for i in range(len(states)+1)]
        self.db.import_playlist('One', 'one', 'csv', tracks)
        for track_id, state in enumerate(states, 1):
            self.db.update(track_id, status=state)
        self.assertEqual(self.db.queue(retry=True, track_ids=list(range(1, len(states)+1))+[1, 99999]), 4)
        for track_id, state in enumerate(states, 1):
            self.assertEqual(self.db.get_track(track_id)['status'], 'pending' if track_id <= 4 else state)
        self.assertEqual(self.db.get_track(len(states)+1)['status'], 'ready')

    def test_empty_selection_never_queues_library_or_resumes_queue(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.assertEqual(self.db.queue(retry=True, track_ids=[]), 0)
        self.assertEqual(self.db.get_track(1)['status'], 'ready')
        self.assertFalse(self.db.settings()['queue_running'])

    def test_existing_library_match_is_shared_across_future_imports(self):
        file = Path(self.directory.name)/'existing.flac'
        file.write_bytes(b'existing')
        with self.db.connect() as db:
            db.execute('INSERT INTO local_files VALUES (?,?,?,?,?)',(str(file),self.song.metadata_key,self.song.isrc,180000,0))
        self.db.import_playlist('One','one','csv',[self.song])
        self.assertEqual(self.db.get_track(1)['status'],'downloaded')
        self.assertEqual(self.db.queue(),0)


class MatchingTests(unittest.TestCase):
    def test_flac_preferred_and_256_mp3_rejected(self):
        options = rank_candidates(track_dict(), responses('mp3',320)+responses('flac')+responses('mp3',256), DEFAULT_SETTINGS)
        self.assertEqual([o['format'] for o in options],['flac','mp3'])
        self.assertTrue(options[0]['strong'])

    def test_wrong_duration_and_locked_files_rejected(self):
        data = responses(length=500)
        data += responses()
        data[1]['files'][0]['isLocked']=True
        self.assertEqual(rank_candidates(track_dict(),data,DEFAULT_SETTINGS),[])

    def test_extra_remix_and_unknown_duration_need_review(self):
        options=rank_candidates(track_dict(),responses(title='Example Song Remix'),DEFAULT_SETTINGS)
        self.assertFalse(options[0]['strong'])
        options=rank_candidates(track_dict(),responses(length=0),DEFAULT_SETTINGS)
        self.assertFalse(options[0]['strong'])

    def test_wrong_title_does_not_match(self):
        self.assertEqual(rank_candidates(track_dict(),responses(title='Another Example Songwriting'),DEFAULT_SETTINGS),[])


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.config=configuration(self.directory.name)
        self.config.data_dir.mkdir()
        self.db=Database(self.config.data_dir/'db.sqlite3')
        self.song=Track('Example Song',['Example Artist'],duration_ms=180000,spotify_id='1'*22)

    async def asyncTearDown(self):
        self.directory.cleanup()

    async def test_search_waits_for_peer_responses_with_millisecond_timeout(self):
        calls = []
        search_options = {}
        async def handler(request):
            calls.append((request.method, request.url.path))
            if request.method == 'POST':
                search_options.update(json.loads(request.content))
                return httpx.Response(200, json={'id':'search-id', 'isComplete':False})
            if request.url.path.endswith('/responses'):
                # A peer taking one second to reply is missed by a 15ms search.
                return httpx.Response(200, json=responses() if search_options['searchTimeout'] >= 1000 else [])
            if request.method == 'DELETE':
                return httpx.Response(204)
            return httpx.Response(200, json={'id':'search-id', 'isComplete':True})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch('app.slskd.asyncio.sleep', new_callable=AsyncMock):
                identity, results = await Slskd(self.config, client).search('Example Artist Example Song', 15)
        self.assertEqual(identity, 'search-id')
        self.assertEqual(search_options['searchTimeout'], 15000)
        self.assertTrue(rank_candidates(track_dict(), results, DEFAULT_SETTINGS)[0]['strong'])
        self.assertEqual(calls, [('POST','/api/v0/searches'), ('GET','/api/v0/searches/search-id'),
                                 ('GET','/api/v0/searches/search-id/responses'), ('DELETE','/api/v0/searches/search-id')])

    async def test_search_results_wait_for_review_when_automatic_download_is_off(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.queue()
        slskd=AsyncMock()
        slskd.search.return_value=('search-id',responses())
        await QueueService(self.db,slskd).process(self.db.claim_next())
        self.assertEqual(self.db.get_track(1)['status'],'review')
        self.assertTrue(self.db.get_track(1)['candidates'][0]['strong'])
        slskd.enqueue.assert_not_awaited()

    async def test_empty_search_is_distinguished_from_rejected_matches(self):
        self.db.import_playlist('One','one','csv',[self.song])
        slskd=AsyncMock()
        service=QueueService(self.db,slskd)
        for remote_results, message in [([], 'No Soulseek peers'),
                                        (responses(length=500), 'No results met the title')]:
            with self.subTest(results=remote_results):
                self.db.queue(retry=True)
                slskd.search.return_value=('search-id',remote_results)
                await service.process(self.db.claim_next())
                track=self.db.get_track(1)
                self.assertEqual(track['status'],'not_found')
                self.assertIn(message,track['error'])
        slskd.enqueue.assert_not_awaited()

    async def test_auto_download_and_duplicate_submission_guard(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.queue()
        self.db.set_settings({'auto_download':True})
        slskd=AsyncMock()
        slskd.search.return_value=('search-id',responses())
        slskd.enqueue.return_value={'transfers':[{'state':'Queued, Remotely','percentComplete':0}]}
        service=QueueService(self.db,slskd)
        await service.process(self.db.claim_next())
        self.assertEqual(self.db.get_track(1)['status'],'queued')
        self.assertEqual(slskd.enqueue.await_count,1)
        with self.assertRaises(ValueError): await service.submit(1,0)
        self.assertEqual(self.db.queue(retry=True),0)

    async def test_lost_response_reconciles_without_new_enqueue(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.update(1,status='review',candidates=rank_candidates(track_dict(),responses(),DEFAULT_SETTINGS))
        slskd=AsyncMock()
        slskd.enqueue.side_effect=httpx.ReadTimeout('lost response')
        service=QueueService(self.db,slskd)
        await service.submit(1,0)
        saved=self.db.get_track(1)
        self.assertEqual(saved['status'],'submitting')
        slskd.downloads.return_value=[{'batchId':saved['batch_id'],'state':'Completed, Succeeded','percentComplete':100}]
        await service.sync()
        self.assertEqual(self.db.get_track(1)['status'],'downloaded')
        self.assertEqual(slskd.enqueue.await_count,1)

    async def test_confirmed_rejection_can_be_retried(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.update(1,status='review',candidates=rank_candidates(track_dict(),responses(),DEFAULT_SETTINGS))
        slskd=AsyncMock()
        slskd.enqueue.side_effect=SubmissionRejected('peer offline')
        await QueueService(self.db,slskd).submit(1,0)
        self.assertEqual(self.db.get_track(1)['status'],'failed')
        self.assertEqual(self.db.queue(retry=True),1)

    async def test_missing_batch_reuses_same_uuid(self):
        self.db.import_playlist('One','one','csv',[self.song])
        candidates=rank_candidates(track_dict(),responses(),DEFAULT_SETTINGS)
        self.db.update(1,status='submitting',selected=candidates[0],batch_id='same-id')
        self.db.set_settings({'queue_running':True})
        with self.db.connect() as db: db.execute('UPDATE tracks SET updated_at=?',(time.time()-100,))
        slskd=AsyncMock()
        slskd.downloads.return_value=[]
        slskd.batch.return_value=None
        slskd.enqueue.return_value={'transfers':[{'state':'Queued'}]}
        service=QueueService(self.db,slskd)
        await service.sync()
        slskd.enqueue.assert_awaited_once_with(candidates[0],'same-id')

    async def test_http_enqueue_rejection_and_conflict_recovery(self):
        async def handler(request):
            if request.method=='POST':
                return httpx.Response(409,text='Already exists')
            return httpx.Response(200,json={'id':'batch','transfers':[{'state':'Queued'}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result=await Slskd(self.config,client).enqueue({'username':'peer','filename':'song.flac','size':1},'batch')
        self.assertEqual(result['id'],'batch')
        async def reject(request):
            return httpx.Response(200,json={'batch':{'id':'b','transfers':[]},'failures':[{'message':'offline'}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
            result=await Slskd(self.config,client).enqueue({'username':'peer','filename':'song.flac','size':1},'batch')
        self.assertEqual(result['failure'],'offline')

    async def test_spotify_pkce_pagination_and_new_schema(self):
        async def handler(request):
            if request.url.path=='/api/token':
                self.assertIn(b'code_verifier=',request.content)
                self.assertNotIn(b'client_secret',request.content)
                return httpx.Response(200,json={'access_token':'a','refresh_token':'r','expires_in':3600})
            if request.url.path.endswith('/items'):
                if request.url.params.get('offset'):
                    return httpx.Response(200,json={'items':[{'item':None}],'next':None})
                return httpx.Response(200,json={'items':[{'item':{'type':'track','id':'1'*22,'name':'Example Song','artists':[{'name':'Example Artist'}],'duration_ms':180000}}],
                    'next':'https://api.spotify.com/v1/playlists/'+'2'*22+'/items?offset=1'})
            return httpx.Response(200,json={'name':'My playlist','items':{'total':2}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            spotify=Spotify(self.config,client)
            state,url=spotify.start_auth()
            self.assertIn('code_challenge_method=S256',url)
            await spotify.callback('code',state,state)
            _,name,tracks,skipped=await spotify.playlist('2'*22)
            self.assertEqual((name,len(tracks),skipped),('My playlist',1,1))
            self.assertEqual(spotify.token_path.stat().st_mode & 0o777,0o600)
            with self.assertRaises(SpotifyError): await spotify.callback('code',state,state)

    async def test_local_api_import_security_and_preferences(self):
        from app.main import create_app
        app=create_app(self.config,start_worker=False)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1') as client:
                response=await client.post('/api/queue',json={})
                self.assertEqual(response.status_code,403)
                self.assertEqual((await client.get('/api/status',headers={'Host':'attacker.example'})).status_code,400)
                csv=b'Track URI,Track Name,Artist Name(s),Track Duration (ms)\nspotify:track:1111111111111111111111,Example Song,Example Artist,180000\n'
                response=await client.post('/api/import/csv',headers={'X-Local-Request':'1'},files=[('files',('one.csv',csv)),('files',('two.csv',csv))])
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.json()['results'][1]['duplicates'],1)
                status=(await client.get('/api/status')).json()
                self.assertEqual(status['total'],1)
                self.assertEqual(status['settings']['min_bitrate'],320)
                self.assertNotIn(self.config.slskd_api_key,json.dumps(status))

    async def test_selection_api_and_selected_downloads_respect_queue_capacity(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db, service = app.state.db, app.state.service
        one = db.import_playlist('One', 'one', 'csv', [self.song, Track('Other', ['Guest'], duration_ms=180000)])
        db.import_playlist('Two', 'two', 'csv', [Track('Outside', ['Example Artist'], duration_ms=180000)])
        headers = {'X-Local-Request': '1'}
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                response = await client.get('/api/artists', params={'playlist_id': one['playlist_id']})
                self.assertEqual(response.json(), [{'name': 'Example Artist', 'track_count': 1}, {'name': 'Guest', 'track_count': 1}])
                response = await client.post('/api/tracks/selection', headers=headers,
                    json={'artists': ['Example Artist', 'Guest'], 'playlist_id': one['playlist_id']})
                self.assertEqual([t['id'] for t in response.json()['items']], [1, 2])
                response = await client.post('/api/queue', headers=headers, json={'track_ids': []})
                self.assertEqual(response.json(), {'queued': 0})
                self.assertFalse(db.settings()['queue_running'])
                response = await client.post('/api/queue', headers=headers, json={'track_ids': [1, 2, 1], 'retry': True})
                self.assertEqual(response.json(), {'queued': 2})
                self.assertEqual(db.get_track(3)['status'], 'ready')
                response = await client.post('/api/queue', headers=headers, json={'track_ids': [-1]})
                self.assertEqual(response.status_code, 422)
                for track_id in [1, 2]:
                    db.update(track_id, status='review', candidates=rank_candidates(track_dict(), responses(), DEFAULT_SETTINGS))
                response = await client.post('/api/tracks/selection', headers=headers, json={'track_ids': [1, 2]})
                self.assertEqual([t['status'] for t in response.json()['items']], ['review', 'review'])
                slskd = AsyncMock()
                slskd.enqueue.return_value = {'transfers': [{'state': 'Queued'}]}
                service.slskd = slskd
                db.set_settings({'max_inflight': 1})
                response = await client.post('/api/tracks/1/download', headers=headers, json={'index': 0})
                self.assertEqual(response.json()['status'], 'queued')
                response = await client.post('/api/tracks/2/download', headers=headers, json={'index': 0})
                self.assertEqual(response.status_code, 400)
                self.assertIn('queue is full', response.json()['detail'])
                self.assertEqual(db.get_track(2)['status'], 'review')
                self.assertEqual(slskd.enqueue.await_count, 1)


class TransferTests(unittest.TestCase):
    def test_completed_failure_is_not_success(self):
        self.assertEqual(transfer_status({'state':'Completed, Errored'}),'failed')
        self.assertEqual(transfer_status({'state':'Completed, Succeeded'}),'downloaded')
        self.assertEqual(transfer_status({'state':272}),'failed')
        self.assertEqual(transfer_status({'state':48}),'downloaded')
        self.assertEqual(transfer_status({'state':'Completed, TimedOut','nextAttemptAt':'future'}),'queued')


if __name__=='__main__':
    unittest.main()
