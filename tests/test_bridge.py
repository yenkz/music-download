import asyncio
import json
from pathlib import Path
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch
import uuid

import httpx

from app.config import Config
from app.db import Database, DEFAULT_SETTINGS
from app.importers import parse_csv, parse_spotify_items
from app.library import link_completed_downloads, scan_library
from app.matching import rank_candidates
from app.models import Track, TrackScope
from app.service import QueueService
from app.slskd import Slskd, SlskdError, SubmissionRejected, transfer_status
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


def queued_batch(candidates, _):
    return {'transfers': [candidate | {'state': 'Queued, Remotely'} for candidate in candidates]}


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

    def test_csv_reads_release_year_genres_and_optional_tempo(self):
        tracks, _ = parse_csv(b'Track Name,Artist Name(s),Album Release Date,Artist Genres,Style,Tempo\n'
                              b'Song,Artist,2017-04-01,"Tech House, Dance",tech house,127.53\n'
                              b'Other,Artist,,,,NaN\n')
        self.assertEqual((tracks[0].release_year, tracks[0].genres, tracks[0].bpm), (2017, ['tech house', 'Dance'], 127.53))
        self.assertEqual((tracks[1].release_year, tracks[1].genres, tracks[1].bpm), (None, [], None))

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

    def test_bulk_scope_uses_all_pages_and_treats_unknown_metadata_explicitly(self):
        songs = [Track(f'Track {i}', ['Björk', 'Guest'], release_year=2018, genres=['Acid House'], bpm=126.5)
                 for i in range(65)]
        exclude = Track('Remix', ['Björk'], release_year=2020, genres=['House', 'Indie Rock'], bpm=126.5)
        unknown = Track('No tempo', ['Björk'], release_year=2018, genres=['House'])
        other = Track('Wrong artist', ['Björk Tribute'], release_year=2018, genres=['House'], bpm=126.5)
        playlist = self.db.import_playlist('One', 'one', 'csv', [*songs, exclude, unknown, other])
        self.db.import_playlist('Two', 'two', 'csv', [Track('Outside', ['Björk'], release_year=2018, genres=['House'], bpm=126.5)])
        scope = TrackScope(playlist_id=playlist['playlist_id'], artist='BJoRK', genre='house', exclude_genre='pop, rock, metal',
                           year_from=2018, year_to=2020, bpm_from=126.5, bpm_to=128)
        result = self.db.library(scope=scope, limit=50)
        self.assertEqual((result['total'], len(result['items'])), (65, 50))
        self.assertEqual(result['missing_metadata']['bpm'], 1)
        self.assertEqual(self.db.library(scope=scope.model_copy(update={'include_unknown': True}))['total'], 66)
        batch = self.db.prepare_bulk(scope)
        self.assertEqual(batch['total'], 65)
        self.assertEqual(self.db.bulk_plan(batch['id'], 20, 60)['searching'], 65)
        self.assertEqual(self.db.get_track(65)['status'], 'pending')
        self.assertEqual(self.db.get_track(66)['status'], 'ready')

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

    def test_scan_relinks_collected_tracks_with_old_or_missing_paths(self):
        root = Path(self.directory.name).resolve() / 'music'
        root.mkdir()
        prior = root / '01 - Song.flac'
        prior.write_bytes(b'old name')
        current = prior.rename(root / f'{self.song.artist} - {self.song.title}.flac')
        other = Track('Other song', ['Other artist'], duration_ms=180000)
        other_file = root / 'Other artist - Other song.flac'
        other_file.write_bytes(b'older download')
        self.db.import_playlist('One', 'one', 'csv', [self.song, other])
        self.db.update(1, status='downloaded', progress=100, local_path=str(prior))
        self.db.update(2, status='downloaded', progress=100)
        tags = {current: self.song, other_file: other}

        def read_tags(path, *, easy):
            track = tags[path]
            return SimpleNamespace(get={'title': [track.title], 'artist': track.artists}.get,
                                   info=SimpleNamespace(length=180))

        with patch('app.library.File', side_effect=read_tags):
            result = scan_library(self.db, [root])
            self.assertEqual((result['matched'], result['relinked']), (0, 2))
            self.assertEqual(scan_library(self.db, [root])['relinked'], 0)
        for track_id, path in enumerate((current, other_file), start=1):
            track = self.db.get_track(track_id)
            self.assertEqual((track['status'], track['progress'], track['local_path']), ('downloaded', 100, str(path)))
        self.assertEqual(self.db.queue(retry=True), 0)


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

    def test_similar_titles_need_review_but_track_numbers_can_match(self):
        match = track_dict()
        self.assertFalse(rank_candidates(match, responses(title='Example Song Part Two'), DEFAULT_SETTINGS)[0]['strong'])
        self.assertTrue(rank_candidates(match, responses(title='01 - Example Artist - Example Song'), DEFAULT_SETTINGS)[0]['strong'])

    def test_shortlist_preserves_a_strong_result_from_an_independent_peer(self):
        primary = responses()[0]
        primary['files'] = [primary['files'][0] | {'filename': rf'Album {i}\Example Artist\Example Song.flac'}
                            for i in range(35)]
        alternate = responses('mp3', 320)[0] | {'username': 'alternate'}
        options = rank_candidates(track_dict(), [primary, alternate], DEFAULT_SETTINGS)
        self.assertEqual(len(options), 30)
        self.assertEqual(options[0]['username'], 'peer')
        self.assertEqual(options[-1]['username'], 'alternate')
        self.assertTrue(options[-1]['strong'])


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
        polls = iter([
            {'isComplete': True, 'endedAt': None},
            {'isComplete': True, 'endedAt': '2026-11-30T22:17:12Z', 'state': 'Completed, TimedOut'},
        ])
        async def handler(request):
            calls.append((request.method, request.url.path))
            if request.url.path.endswith('/server'):
                return httpx.Response(200, json={'isConnected': True, 'isLoggedIn': True})
            if request.method == 'POST':
                search_options.update(json.loads(request.content))
                return httpx.Response(200, json={'id':'search-id', 'isComplete':False})
            if request.url.path.endswith('/responses'):
                # A peer taking one second to reply is missed by a 15ms search.
                return httpx.Response(200, json=responses() if search_options['searchTimeout'] >= 1000 else [])
            if request.method == 'DELETE':
                return httpx.Response(204)
            return httpx.Response(200, json=next(polls))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch('app.slskd.asyncio.sleep', new_callable=AsyncMock):
                identity, results = await Slskd(self.config, client).search('Example Artist Example Song', 15)
        self.assertEqual(identity, 'search-id')
        self.assertEqual(search_options['searchTimeout'], 15000)
        self.assertTrue(rank_candidates(track_dict(), results, DEFAULT_SETTINGS)[0]['strong'])
        self.assertEqual(calls, [('GET','/api/v0/server'), ('POST','/api/v0/searches'),
                                 ('GET','/api/v0/searches/search-id'), ('GET','/api/v0/searches/search-id'),
                                 ('GET','/api/v0/searches/search-id/responses'), ('DELETE','/api/v0/searches/search-id')])

    async def test_offline_searches_stay_pending_through_login_and_a_disconnect(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.db.queue()
        calls = []
        sessions = iter([False, True, False])

        def handler(request):
            calls.append(request.method)
            if request.url.path.endswith('/server'):
                return httpx.Response(200, json={'isConnected': True, 'isLoggedIn': next(sessions)})
            return httpx.Response(409)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            service = QueueService(self.db, Slskd(self.config, client))
            with patch('app.service.asyncio.sleep', new_callable=AsyncMock):
                for _ in range(2):
                    await service.process(self.db.claim_next())
                    track = self.db.get_track(1)
                    self.assertEqual(track['status'], 'pending')
                    self.assertIsNone(track['error'])
        self.assertEqual(calls, ['GET', 'GET', 'POST', 'GET'])

    async def test_errored_or_unfinalized_searches_are_not_empty_results(self):
        for state in ('errored', 'unfinalized'):
            with self.subTest(state=state):
                calls = []
                search = {'id': 'search-id', 'isComplete': True}
                if state == 'errored':
                    search |= {'endedAt': '2026-11-30T22:17:12Z', 'state': 'Completed, Errored'}

                def handler(request):
                    calls.append((request.method, request.url.path))
                    if request.url.path.endswith('/server'):
                        return httpx.Response(200, json={'isConnected': True, 'isLoggedIn': True})
                    if request.method == 'DELETE':
                        return httpx.Response(204)
                    return httpx.Response(200, json=search)

                deadline = asyncio.timeout
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    with patch('app.slskd.asyncio.timeout', side_effect=lambda _: deadline(0)):
                        with self.assertRaisesRegex(SlskdError, 'Errored|did not finish saving'):
                            await Slskd(self.config, client).search('Example Song', 15)
                self.assertEqual(calls, [('GET', '/api/v0/server'), ('POST', '/api/v0/searches')] +
                                 ([('DELETE', '/api/v0/searches/search-id')] if state == 'errored' else []))

    async def test_search_results_wait_for_review_when_automatic_download_is_off(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.queue()
        slskd=AsyncMock()
        slskd.search.return_value=('search-id',responses())
        await QueueService(self.db,slskd).process(self.db.claim_next())
        self.assertEqual(self.db.get_track(1)['status'],'review')
        self.assertTrue(self.db.get_track(1)['candidates'][0]['strong'])
        slskd.enqueue.assert_not_awaited()

    async def test_fast_search_finishes_on_a_strong_match(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.db.request_search(1)
        self.db.set_settings({'fast_search': True})
        slskd = AsyncMock()
        slskd.search.return_value = ('fast-id', responses())
        await QueueService(self.db, slskd).process(self.db.claim_next())
        slskd.search.assert_awaited_once_with('Example Artist Example Song', 7)
        self.assertEqual(self.db.get_track(1)['search_id'], 'fast-id')
        self.assertEqual(self.db.get_track(1)['status'], 'review')

    async def test_deeper_search_merges_matches_and_preserves_recording_checks(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.db.set_settings({'fast_search': True})
        slskd = AsyncMock()
        slskd.search.side_effect = [
            ('fast-id', responses(length=0) + responses(title='Example Song Remix')),
            ('deep-id', responses() + responses(length=400) + [
                responses('mp3', 320)[0] | {'username': 'alternate'}]),
        ]
        prepared = self.db.prepare_bulk(TrackScope())
        plan = self.db.bulk_plan(prepared['id'], 10, 0)
        self.db.confirm_bulk(prepared['id'], plan['streaming_revision'], approve_remaining=True)
        await QueueService(self.db, slskd).process(self.db.claim_next())
        self.assertEqual(slskd.search.await_args_list, [call('Example Artist Example Song', 7), call('Example Song', 15)])
        track = self.db.get_track(1)
        self.assertEqual((track['status'], track['search_id']), ('approved', 'deep-id'))
        self.assertEqual(track['bulk_fallback']['username'], 'alternate')
        self.assertEqual([item['strong'] for item in track['candidates']], [True, True, False])

    async def test_failed_deeper_search_keeps_first_pass_review_results(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.db.request_search(1)
        self.db.set_settings({'fast_search': True, 'search_seconds': 6})
        slskd = AsyncMock()
        slskd.search.side_effect = [('fast-id', responses(length=0)), SlskdError('Unavailable')]
        await QueueService(self.db, slskd).process(self.db.claim_next())
        self.assertEqual(slskd.search.await_args_list, [call('Example Artist Example Song', 5), call('Example Song', 6)])
        track = self.db.get_track(1)
        self.assertEqual((track['status'], track['search_id']), ('review', 'fast-id'))
        self.assertIn('deeper search could not finish', track['error'])
        self.assertFalse(track['candidates'][0]['strong'])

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
                self.assertEqual(track['search_rejections'], {'duration': 1} if remote_results else {})
        slskd.enqueue.assert_not_awaited()

    async def test_a_preference_change_during_search_cannot_auto_approve_an_excluded_file(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.db.set_settings({'auto_download': True})
        self.db.request_search(1)
        slskd = AsyncMock()

        async def change_preferences(*_):
            self.db.set_settings({'quality': 'mp3'})
            return 'search-id', responses()

        slskd.search.side_effect = change_preferences
        await QueueService(self.db, slskd).process(self.db.claim_next())
        self.assertEqual(self.db.get_track(1)['status'], 'not_found')
        self.assertIsNone(self.db.get_track(1)['selected'])
        self.db.set_settings({'quality': 'flac_mp3'})
        self.assertEqual(self.db.get_track(1)['status'], 'review')

    async def test_auto_download_and_duplicate_submission_guard(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.queue()
        self.db.set_settings({'auto_download':True})
        slskd=AsyncMock()
        slskd.search.return_value=('search-id',responses())
        slskd.enqueue.side_effect=queued_batch
        service=QueueService(self.db,slskd)
        await service.process(self.db.claim_next())
        self.assertEqual(self.db.get_track(1)['status'], 'approved')
        service.schedule(self.db.settings())
        await asyncio.gather(*service.submissions)
        self.assertEqual(self.db.get_track(1)['status'],'queued')
        self.assertEqual(slskd.enqueue.await_count,1)
        with self.assertRaises(ValueError):
            await service.submit(1, 0, '0' * 64)
        self.assertEqual(self.db.queue(retry=True),0)

    async def test_completed_transfer_links_to_the_final_filename_after_restart(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song])
        self.db.update(1, status='queued', batch_id='test-batch')
        transfer_id = str(uuid.uuid4())
        slskd = AsyncMock()
        slskd.downloads.return_value = [
            {'id': transfer_id, 'batchId': 'test-batch', 'state': 'Completed, Succeeded', 'percentComplete': 100},
        ]
        service = QueueService(self.db, slskd)
        await service.sync()
        self.assertEqual(self.db.get_track(1)['status'], 'downloaded')
        self.assertEqual(self.db.get_track(1)['collection_state'], 'finalizing')
        self.assertEqual(self.db.library(status='downloaded')['total'], 0)
        self.assertIsNone(self.db.get_track(1)['local_path'])

        downloads = Path(self.directory.name).resolve() / 'music'
        completions = Path(self.directory.name) / 'handled'
        downloads.mkdir()
        completions.mkdir()
        final = downloads / 'Example Artist - Example Song [2].flac'
        final.write_bytes(b'downloaded bytes')
        receipt = completions / f'{transfer_id}.json'
        event = {'type': 'DownloadFileComplete', 'localFilename': '/downloads/old-name.flac',
                 'transfer': {'id': transfer_id, 'size': final.stat().st_size},
                 'localFile': {'path': f'../music/{final.name}'}}

        restarted = Database(self.db.path)
        receipt.write_text(json.dumps(event))
        link_completed_downloads(restarted, downloads, completions)
        self.assertIsNone(restarted.get_track(1)['local_path'])

        event['localFile']['path'] = final.name
        receipt.write_text(json.dumps(event))
        file_isrc = 'XXAAA2600002'
        tags = SimpleNamespace(get={'title': [self.song.title], 'artist': self.song.artists,
                                    'isrc': [file_isrc]}.get, info=SimpleNamespace(length=180))
        with patch('app.library.File', return_value=tags) as read_tags:
            link_completed_downloads(restarted, downloads, completions)
            scan_library(restarted, [downloads])
            read_tags.assert_called_once_with(final, easy=True)
        self.assertEqual(restarted.get_track(1)['local_path'], str(final))
        self.assertEqual(restarted.get_track(1)['collection_state'], 'verified')
        self.assertEqual(restarted.library(status='downloaded')['total'], 1)
        self.assertEqual(restarted.library(compact=True)['items'][0]['local_filename'], final.name)
        restarted.import_playlist('Different metadata', 'different', 'csv', [
            Track('Alternate title', ['Different artist'], isrc=file_isrc),
        ])
        self.assertEqual(restarted.get_track(2)['local_path'], str(final))
        with restarted.connect() as conn:
            index = conn.execute('EXPLAIN QUERY PLAN SELECT path FROM local_files WHERE isrc=?',
                                 (file_isrc,)).fetchone()
            self.assertIn('local_isrc', index['detail'])
        slskd.enqueue.assert_not_awaited()

    async def test_search_worker_refills_while_automatic_submission_waits(self):
        self.db.import_playlist('One', 'one', 'csv', [
            self.song, Track('Next Song', ['Example Artist'], duration_ms=180000),
        ])
        self.db.set_settings({'auto_download': True, 'search_workers': 1})
        self.db.queue()
        sending, searched = asyncio.Event(), asyncio.Event()
        slskd = AsyncMock()
        slskd.downloads.return_value = []

        async def search(query, _):
            if query.endswith('Next Song'):
                searched.set()
                return 'second', responses(title='Next Song')
            return 'first', responses()

        async def enqueue(*_):
            sending.set()
            await asyncio.Future()

        slskd.search.side_effect = search
        slskd.enqueue.side_effect = enqueue
        service = QueueService(self.db, slskd, download_slots=1)
        service.start()
        try:
            await asyncio.wait_for(asyncio.gather(sending.wait(), searched.wait()), timeout=1)
            self.assertEqual(self.db.get_track(1)['status'], 'submitting')
            self.assertEqual(self.db.get_track(2)['status'], 'approved')
            self.assertIsNone(self.db.get_track(2)['bulk_fallback'])
        finally:
            await service.stop()

    async def test_lost_response_reconciles_without_new_enqueue(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.update(1,status='review',candidates=rank_candidates(track_dict(),responses(),DEFAULT_SETTINGS))
        slskd=AsyncMock()
        slskd.enqueue.side_effect=httpx.ReadTimeout('lost response')
        service=QueueService(self.db,slskd)
        await service.submit(1, 0, self.db.get_track(1)['candidate_revision'])
        service.schedule(self.db.settings())
        await asyncio.gather(*service.submissions)
        saved = self.db.get_track(1)
        slskd.downloads.return_value = [saved['selected'] | {'batchId': saved['batch_id'],
            'state': 'Completed, Succeeded', 'percentComplete': 100}]
        await service.sync()
        self.assertEqual(self.db.get_track(1)['status'],'downloaded')
        self.assertEqual(slskd.enqueue.await_count,1)

    async def test_confirmed_rejection_can_be_retried(self):
        self.db.import_playlist('One','one','csv',[self.song])
        self.db.update(1,status='review',candidates=rank_candidates(track_dict(),responses(),DEFAULT_SETTINGS))
        slskd=AsyncMock()
        slskd.enqueue.side_effect=SubmissionRejected('peer offline')
        service = QueueService(self.db, slskd)
        await service.submit(1, 0, self.db.get_track(1)['candidate_revision'])
        service.schedule(self.db.settings())
        await asyncio.gather(*service.submissions)
        self.assertEqual(self.db.get_track(1)['status'],'failed')
        self.assertEqual(self.db.queue(retry=True),1)

    async def test_missing_batch_reuses_same_uuid(self):
        self.db.import_playlist('One','one','csv',[self.song])
        candidates=rank_candidates(track_dict(),responses(),DEFAULT_SETTINGS)
        self.db.update(1, status='approved', selected=candidates[0])
        self.db.start_submissions([(self.db.get_track(1), candidates[0])], 'same-id', 1)
        self.db.set_settings({'queue_running':True})
        with self.db.connect() as db: db.execute('UPDATE tracks SET updated_at=?',(time.time()-100,))
        slskd=AsyncMock()
        slskd.downloads.return_value=[]
        slskd.batch.return_value=None
        slskd.enqueue.side_effect = httpx.ReadTimeout('replay response lost')
        service=QueueService(self.db,slskd)
        await service.sync()
        await asyncio.gather(*service.submissions)
        slskd.enqueue.assert_awaited_once_with(candidates,'same-id')
        self.assertEqual(self.db.get_track(1)['status'], 'held')
        with self.db.connect() as db:
            db.execute('UPDATE tracks SET updated_at=?', (time.time() - 100,))
        await service.sync()
        slskd.enqueue.assert_awaited_once()

    async def test_manual_searches_take_next_slot_without_starving_bulk(self):
        songs = [Track(f'Song {index}', ['Artist']) for index in range(1, 7)]
        self.db.import_playlist('One', 'one', 'csv', songs)
        self.db.queue()
        for track_id in range(2, 6):
            self.assertTrue(self.db.request_search(track_id))
        slskd = AsyncMock()
        slskd.search.return_value = ('fixture-search', [])
        service = QueueService(Database(self.db.path), slskd)
        for _ in songs:
            service.schedule(self.db.settings() | {'search_workers': 1})
            await asyncio.gather(*service.jobs)
        queries = [call.args[0] for call in slskd.search.await_args_list]
        self.assertEqual(queries[0], 'Artist Song 2')
        self.assertLess(queries.index('Artist Song 1'), queries.index('Artist Song 5'))
        self.assertEqual(set(queries), {f'Artist {song.title}' for song in songs})

    async def test_http_enqueue_rejection_and_conflict_recovery(self):
        async def handler(request):
            if request.method=='POST':
                return httpx.Response(409,text='Already exists')
            return httpx.Response(200,json={'id':'batch','transfers':[{'state':'Queued'}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result=await Slskd(self.config,client).enqueue([{'username':'peer','filename':'song.flac','size':1}],'batch')
        self.assertEqual(result['id'],'batch')
        async def reject(request):
            self.assertEqual(json.loads(request.content)['files'], [
                {'filename': 'song.flac', 'size': 1}, {'filename': 'other.flac', 'size': 2},
            ])
            return httpx.Response(207, json={'batch': {'id': 'b', 'transfers': [{'filename': 'other.flac'}]},
                                          'failures': [{'filename': 'song.flac', 'message': 'offline'}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
            result = await Slskd(self.config, client).enqueue([
                {'username': 'peer', 'filename': 'song.flac', 'size': 1},
                {'username': 'peer', 'filename': 'other.flac', 'size': 2},
            ], 'batch')
        self.assertEqual(result['failures'], [{'filename': 'song.flac', 'message': 'offline'}])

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

    async def test_liked_songs_import_paginates_and_keeps_existing_tracks(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        spotify = app.state.spotify
        _, url = spotify.start_auth()
        self.assertIn('user-library-read', httpx.URL(url).params['scope'].split())
        spotify.tokens = {'access_token': 'a', 'scope': 'playlist-read-private', 'expires_at': time.time()+3600}
        artist_id = 'a'*22
        first = {'id': self.song.spotify_id, 'type': 'track', 'name': self.song.title, 'duration_ms': 180000,
                 'artists': [{'id': artist_id, 'name': self.song.artist}], 'album': {'release_date': '2021-03'}}
        second = first | {'id': '2'*22, 'name': 'Second song'}
        calls = []

        def spotify_api(request):
            calls.append(request.url.path)
            if request.url.path == '/v1/me/tracks':
                if request.url.params.get('offset'):
                    return httpx.Response(200, json={'items': [{'track': second}, {'track': None}], 'next': None})
                self.assertEqual(request.url.params['limit'], '50')
                return httpx.Response(200, json={'items': [{'track': first}],
                    'next': 'https://api.spotify.com/v1/me/tracks?limit=50&offset=50'})
            if request.url.path == '/v1/artists/'+artist_id:
                return httpx.Response(200, json={'id': artist_id, 'genres': ['Techno']})
            if request.url.path == '/v1/audio-features':
                return httpx.Response(200, json={'audio_features': [{'id': self.song.spotify_id, 'tempo': 129.75}, None]})
            return httpx.Response(403)

        db = app.state.db
        db.import_playlist('Earlier CSV', 'one', 'csv', [self.song])
        db.update(1, status='downloaded')
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.MockTransport(spotify_api)) as spotify_client:
                spotify.client = spotify_client
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                             headers={'X-Local-Request': '1'}) as client:
                    response = await client.post('/api/import/spotify/liked-songs')
                    self.assertIn('reconnect', response.json()['detail'])
                    spotify.tokens['scope'] += ' user-library-read'
                    response = await client.post('/api/import/spotify/liked-songs')
                    self.assertEqual(response.status_code, 200)
                    imported = response.json()
                    self.assertEqual((imported['name'], imported['new'], imported['duplicates'], imported['skipped']),
                                     ('Liked Songs', 1, 1, 1))
                    self.assertEqual(calls, ['/v1/me/tracks', '/v1/me/tracks', '/v1/artists', '/v1/artists/'+artist_id, '/v1/audio-features'])
                    filtered = (await client.get('/api/tracks', params={'playlist_id': imported['playlist_id'],
                        'genre': 'techno', 'year_from': 2021, 'bpm_from': 129.75})).json()
                    self.assertEqual(filtered['total'], 1)
                    self.assertEqual(filtered['items'][0]['status'], 'downloaded')
                    self.assertEqual(filtered['missing_metadata']['bpm'], 1)
                    bad_filter = await client.get('/api/tracks', params={'year_from': 2023, 'year_to': 2020})
                    self.assertEqual(bad_filter.status_code, 422)
                    repeated = (await client.post('/api/import/spotify/liked-songs')).json()
                    self.assertEqual((repeated['playlist_id'], repeated['new']), (imported['playlist_id'], 0))

    async def test_liked_songs_authorization_starts_import_automatically(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        saved = {'track': {'id': '1'*22, 'type': 'track', 'name': 'Saved Song',
                           'artists': [{'name': 'Artist'}], 'album': {'release_date': '2020'}}}
        metadata_started = asyncio.Event()
        release_metadata = asyncio.Event()

        async def spotify_api(request):
            if request.url.path == '/api/token':
                return httpx.Response(200, json={'access_token': 'fixture', 'refresh_token': 'refresh',
                    'scope': 'user-library-read', 'expires_in': 3600})
            if request.url.path == '/v1/me/tracks':
                return httpx.Response(200, json={'total': 1, 'items': [saved], 'next': None})
            if request.url.path == '/v1/audio-features':
                metadata_started.set()
                await release_metadata.wait()
                return httpx.Response(200, json={'audio_features': [{'id': '1'*22, 'tempo': 132.25}]})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(spotify_api)) as spotify_client:
            app.state.spotify.client = spotify_client
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                             headers={'X-Local-Request': '1'}) as client:
                    auth = await client.post('/api/spotify/connect', json={'import_liked_songs': True})
                    state = httpx.URL(auth.json()['url']).params['state']
                    callback = await client.get('/api/spotify/callback', params={'code': 'fixture', 'state': state})
                    self.assertEqual(callback.headers['location'], '/?spotify=liked')
                    await asyncio.wait_for(metadata_started.wait(), timeout=2)
                    status = (await client.get('/api/status')).json()['spotify']['liked_songs_import']
                    self.assertEqual(status['phase'], 'enriching')
                    self.assertEqual(status['result']['new'], 1)
                    self.assertEqual(app.state.db.get_track(1)['title'], 'Saved Song')
                    release_metadata.set()
                    async with asyncio.timeout(2):
                        while app.state.db.get_track(1)['bpm'] is None:
                            await asyncio.sleep(.01)
                    self.assertEqual(app.state.db.get_track(1)['bpm'], 132.25)

    async def test_liked_songs_retries_a_bad_gateway_page_at_smaller_size(self):
        calls = []

        def handler(request):
            offset = request.url.params.get('offset', '0')
            limit = request.url.params['limit']
            calls.append((offset, limit))
            if offset == '1' and limit == '50':
                return httpx.Response(502)
            track = {'id': str(int(offset)+1)*22, 'type': 'track', 'name': 'Track '+offset, 'artists': [{'name': 'Artist'}]}
            next_page = 'https://api.spotify.com/v1/me/tracks?offset=1&limit=50' if offset == '0' else None
            return httpx.Response(200, json={'items': [{'track': track}], 'total': 2, 'next': next_page})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            spotify = Spotify(self.config, client)
            spotify.tokens = {'access_token': 'fixture', 'scope': 'user-library-read', 'expires_at': time.time()+3600}
            with patch('app.spotify.asyncio.sleep', new_callable=AsyncMock):
                tracks, skipped = await spotify.read_liked_songs()
        self.assertEqual(calls, [('0', '50')] + [('1', '50')]*4 + [('1', '25')])
        self.assertEqual(([track.title for track in tracks], skipped), (['Track 0', 'Track 1'], 0))

    async def test_metadata_csv_updates_only_tracks_in_the_requested_playlist(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db = app.state.db
        liked = db.import_playlist('Liked Songs', 'spotify:liked-songs', 'spotify', [self.song])
        db.import_playlist('Other playlist', 'other', 'csv', [Track('Other', ['Artist'], spotify_id='2'*22)])
        csv = ('title,artist,spotify_id,genre,bpm\n'+f'Example Song,Example Artist,{"1"*22},House,128\n'
               +f'Other,Artist,{"2"*22},Rock,120\n').encode()
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1') as client:
                result = await client.post(f"/api/playlists/{liked['playlist_id']}/metadata",
                    files={'file': ('metadata.csv', csv)}, headers={'X-Local-Request': '1'})
        self.assertEqual(result.json(), {'updated': 1})
        self.assertEqual((db.get_track(1)['genres'], db.get_track(1)['bpm']), (['House'], 128))
        self.assertEqual(db.get_track(2)['genres'], [])
        self.assertEqual(len(db.summary()['playlists']), 2)

    async def test_confirmed_bulk_uses_one_fallback_after_known_failure(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db, service = app.state.db, app.state.service
        liked = db.import_playlist('Liked Songs', 'spotify:liked-songs', 'spotify', [self.song,
            Track('Uncertain Song', ['Example Artist'], duration_ms=180000),
            Track('Missing Song', ['Example Artist'], duration_ms=180000)])
        db.queue(liked['playlist_id'])
        searching = db.claim_next()
        db.set_settings({'auto_download': True, 'max_inflight': 1})
        slskd = AsyncMock()
        slskd.search.side_effect = [('search-1', responses('mp3', 320)+responses()),
                                    ('search-2', responses(title='Uncertain Song', length=0)), ('search-3', [])]
        service.slskd = slskd
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                batch = (await client.post('/api/bulk', json={'playlist_id': liked['playlist_id']})).json()
                path = f"/api/bulk/{batch['id']}"
                self.assertEqual(batch['total'], 3)
                self.assertIsNone((await client.get(path)).json()['revision'])
                await service.process(searching)
                await service.process(db.claim_next())
                await service.process(db.claim_next())
                slskd.enqueue.assert_not_awaited()
                preview = (await client.get(path)).json()
                self.assertEqual((preview['ready'], preview['uncertain'], preview['missing']), (1, 1, 1))
                track = preview['items'][0]
                self.assertEqual((track['bulk_best']['format'], track['bulk_fallback']['format']), ('flac', 'mp3'))
                wrong_revision = await client.post(path+'/confirm', json={'revision': '0'*64})
                self.assertEqual(wrong_revision.status_code, 400)
                confirmation = {'revision': preview['revision']}
                self.assertEqual((await client.post(path+'/confirm', json=confirmation)).json(), {'queued': 1})
                self.assertEqual((await client.post(path+'/confirm', json=confirmation)).json(), {'queued': 1})
                self.assertEqual(db.get_track(2)['status'], 'review')
                self.assertEqual(db.get_track(3)['status'], 'not_found')

        approved = db.approval_group(1, ())[0]
        slskd.enqueue.side_effect = [httpx.ReadTimeout('lost response'), queued_batch([approved['bulk_fallback']], None)]
        service.schedule(db.settings())
        primary = db.get_track(1)
        await asyncio.gather(*service.submissions)
        slskd.downloads.return_value = []
        slskd.batch.return_value = None
        await service.sync()
        self.assertEqual(db.get_track(1)['status'], 'held')
        self.assertEqual(db.approval_group(1, ()), [])
        for transfer in ({'state': 'Errored'}, {'state': 'Completed, TimedOut', 'nextAttemptAt': 'future'}):
            slskd.downloads.return_value = [transfer | {'batchId': primary['batch_id'], 'filename': primary['selected']['filename']}]
            await service.sync()
            self.assertEqual(db.get_track(1)['status'], 'queued')
        slskd.downloads.return_value = [{'batchId': primary['batch_id'], 'filename': primary['selected']['filename'],
                                         'state': 'Completed, Rejected'}]
        await service.sync()
        service = QueueService(Database(db.path), slskd)
        approved = db.approval_group(1, ())[0]
        self.assertIn('confirmed fallback', approved['bulk_warning'])
        service.schedule(db.settings())
        fallback = db.get_track(1)
        self.assertNotEqual(fallback['batch_id'], primary['batch_id'])
        service.apply_transfer(primary, {'state': 'Completed, Succeeded'})
        await asyncio.gather(*service.submissions)
        self.assertEqual([call.args[0][0]['format'] for call in slskd.enqueue.await_args_list], ['flac', 'mp3'])
        slskd.downloads.return_value = [{'batchId': fallback['batch_id'], 'filename': fallback['selected']['filename'],
                                         'state': 'Completed, Rejected'}]
        await service.sync()
        self.assertEqual(db.get_track(1)['status'], 'failed')
        self.assertEqual(db.approval_group(1, ()), [])

    async def test_playlist_download_without_review_queues_only_strong_matches(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db, service = app.state.db, app.state.service
        playlist = db.import_playlist('Test playlist', 'test', 'csv', [self.song,
            Track('Another Song', ['Example Artist'], duration_ms=180000),
            Track('Uncertain Song', ['Example Artist'], duration_ms=180000),
            Track('Unselected Song', ['Example Artist'], duration_ms=180000)])
        db.import_playlist('Other playlist', 'other', 'csv', [Track('Other Song', ['Example Artist'], duration_ms=180000)])
        slskd = AsyncMock()
        slskd.search.side_effect = [('saved', responses() + responses('mp3', 320)),
                                    ('strong', responses(title='Another Song')),
                                    ('uncertain', responses(title='Uncertain Song', length=0))]
        service.slskd = slskd
        db.queue(track_ids=[1], review_only=True)
        await service.process(db.claim_next())
        self.assertEqual(db.get_track(1)['status'], 'review')

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                await client.post('/api/queue/pause')
                result = await client.post('/api/bulk', json={'playlist_id': playlist['playlist_id'],
                    'track_ids': [1, 2, 3, 5], 'download_directly': True})
                self.assertEqual(result.status_code, 200)
                batch = result.json()
                self.assertEqual(batch['total'], 3)
                path = f"/api/bulk/{batch['id']}"
                plan = (await client.get(path)).json()
                self.assertEqual((plan['confirmed_count'], plan['approved'], plan['queued_searches']), (1, 1, 2))
                self.assertIsNone(plan['streaming_revision'])
                self.assertEqual(db.get_track(1)['bulk_fallback']['format'], 'mp3')
                self.assertFalse(db.settings()['queue_running'])
                self.assertTrue(db.settings()['queue_paused'])

                await client.post('/api/queue/resume')
                await service.process(db.claim_next())
                await service.process(db.claim_next())
                plan = (await client.get(path)).json()
                self.assertEqual((plan['confirmed_count'], plan['approved'], plan['uncertain']), (2, 2, 1))
                self.assertEqual([db.get_track(i)['status'] for i in range(1, 6)],
                                 ['approved', 'approved', 'review', 'ready', 'ready'])
                self.assertIsNone(db.get_track(3)['selected'])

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
                self.assertEqual(status['transfer_slots']['bridge'], 0)
                self.assertIsNone(status['transfer_slots']['external'])
                self.assertFalse(status['settings']['fast_search'])
                self.assertEqual(status['settings']['peer_slot_target'], 0)
                headers = {'X-Local-Request': '1'}
                updated = await client.put('/api/settings', headers=headers, json={'fast_search': True, 'peer_slot_target': 2})
                self.assertEqual(updated.status_code, 200)
                self.assertTrue(updated.json()['fast_search'])
                self.assertEqual(updated.json()['peer_slot_target'], 2)
                rejected = await client.put('/api/settings', headers=headers, json={'peer_slot_target': -1})
                self.assertEqual(rejected.status_code, 422)

    async def test_library_shell_versions_assets_and_find_accepts_ready_tracks(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        app.state.db.import_playlist('Test', 'test', 'csv', [self.song])
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                shell = await client.get('/')
                self.assertEqual(shell.headers['cache-control'], 'no-cache')
                self.assertRegex(shell.text, r'/static/app\.js\?v=[a-f0-9]{12}')
                self.assertRegex(shell.text, r'/static/style\.css\?v=[a-f0-9]{12}')
                result = await client.post('/api/tracks/1/retry')
                self.assertEqual(result.status_code, 200)
                self.assertEqual(app.state.db.get_track(1)['status'], 'pending')
                self.assertEqual((await client.post('/api/tracks/1/retry')).status_code, 400)

    async def test_library_column_filters_apply_across_pages_and_to_bulk_preparation(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db = app.state.db
        songs = [Track(f'Straße % Mix {index}', ['Example Artist'], 'Älbum_One', 179500, genres=['House'])
                 for index in range(205)]
        other_songs = [
            Track('Straße Missing Percent', ['Example Artist'], 'Älbum_One', 180000, genres=['House']),
            Track('Straße % Wrong Album', ['Example Artist'], 'ÄlbumXOne', 180000, genres=['House']),
            Track('Straße % Short', ['Example Artist'], 'Älbum_One', 179499, genres=['House']),
            Track('Straße % Long', ['Example Artist'], 'Älbum_One', 180500, genres=['House']),
            Track('Straße % Unknown Length', ['Example Artist'], 'Älbum_One', 0, genres=['House']),
            Track('Straße % Other Artist', ['Guest'], 'Älbum_One', 180000, genres=['House']),
            Track('Straße % Other Genre', ['Example Artist'], 'Älbum_One', 180000, genres=['Rock']),
            Track('Straße % Collected', ['Example Artist'], 'Älbum_One', 180000, genres=['House']),
        ]
        playlist = db.import_playlist('Test', 'test', 'csv', songs + other_songs)
        db.update(len(songs) + len(other_songs), status='downloaded')
        db.import_playlist('Other', 'other', 'csv', [
            Track('Straße % Outside', ['Example Artist'], 'Älbum_One', 180000, genres=['House']),
        ])
        scope = {'playlist_id': playlist['playlist_id'], 'title': 'STRASSE %', 'album': 'älbum_',
                 'duration_from': 180, 'duration_to': 180, 'artist': 'Example Artist', 'genre': 'House', 'status': 'ready'}
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                for limit in (50, 100, 150, 200):
                    result = (await client.get('/api/tracks', params=scope | {'limit': limit, 'compact': True})).json()
                    self.assertEqual((result['total'], result['downloadable']), (205, 205))
                    self.assertEqual([track['id'] for track in result['items']], list(range(1, limit + 1)))
                result = (await client.get('/api/tracks', params=scope | {'limit': 200, 'offset': 200})).json()
                self.assertEqual([track['id'] for track in result['items']], list(range(201, 206)))
                invalid = await client.get('/api/tracks', params=scope | {'duration_to': 179})
                self.assertEqual(invalid.status_code, 422)
                selection = await client.post('/api/bulk/count', json=scope | {'track_ids': [1, 205, 206]})
                self.assertEqual(selection.json(), {'downloadable': 2})
                batch = await client.post('/api/bulk', json=scope)
                self.assertEqual(batch.json()['total'], 205)
                self.assertEqual(db.get_track(205)['status'], 'pending')
                self.assertEqual(db.get_track(206)['status'], 'ready')

    async def test_library_query_combines_accent_insensitive_terms_for_listing_and_bulk(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db = app.state.db
        songs = [
            Track('Human Behavíour', ['Björk', 'Guést'], 'Début', 180000),
            Track('Human Behavíour', ['Björk'], 'Live', 190000),
            Track('Other', ['Björk'], 'Début', 180000),
            Track('Human Behavíour', ['Other'], 'Début', 180000, genres=['Guest']),
        ]
        playlist = db.import_playlist('Test', 'test', 'csv', songs)['playlist_id']
        db.import_playlist('Other', 'other', 'csv', [
            Track('Human Behavíour Live', ['Björk', 'Guést'], 'Début', 180000),
        ])
        scope = {'playlist_id': playlist, 'query': 'DEBUT behaviour BJO\u0308RK guest', 'status': 'ready'}
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                listing = (await client.get('/api/tracks', params=scope)).json()
                self.assertEqual([track['id'] for track in listing['items']], [1])
                self.assertEqual(listing['downloadable'], 1)
                self.assertEqual((await client.post('/api/bulk/count', json=scope)).json(), {'downloadable': 1})
                batch = (await client.post('/api/bulk', json=scope)).json()
                self.assertEqual(batch['total'], 1)
                self.assertEqual(db.get_track(1)['status'], 'pending')
                self.assertEqual(db.get_track(5)['status'], 'ready')

    async def test_compact_library_revision_tracks_metadata_progress_membership_and_eligibility(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db = app.state.db
        songs = [self.song, Track('Other', ['Guest'], duration_ms=180000)]
        playlist = db.import_playlist('Test', 'test', 'csv', songs)['playlist_id']
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                async def page():
                    listing = (await client.get('/api/tracks', params={'playlist_id': playlist, 'compact': True})).json()
                    self.assertEqual(listing['tracks_revision'], (await client.get('/api/status')).json()['tracks_revision'])
                    return listing

                initial = await page()
                self.assertEqual(await page(), initial)
                metadata = Track(self.song.title, self.song.artists, spotify_id=self.song.spotify_id, genres=['House'], bpm=128)
                self.assertEqual(db.enrich_spotify_tracks([metadata], playlist), 1)
                tagged = await page()
                self.assertNotEqual(tagged['tracks_revision'], initial['tracks_revision'])
                self.assertEqual(tagged['items'][0]['genres'], ['House'])
                db.update(1, status='downloading', progress=25)
                downloading = await page()
                db.update(1, progress=50)
                advanced = await page()
                self.assertNotEqual(advanced['tracks_revision'], downloading['tracks_revision'])
                self.assertEqual(advanced['items'][0]['progress'], 50)
                db.update(1, progress=50)
                self.assertEqual(await page(), advanced)
                db.import_playlist('Test', 'test', 'csv', songs[1:])
                reimported = await page()
                self.assertNotEqual(reimported['tracks_revision'], advanced['tracks_revision'])
                self.assertEqual([track['id'] for track in reimported['items']], [2])
                batch = db.prepare_bulk(TrackScope(playlist_id=playlist))
                draft = await page()
                self.assertEqual(draft['downloadable'], 0)
                with db.connect() as conn:
                    conn.execute('UPDATE bulk_batches SET confirmed_count=0 WHERE id=?', (batch['id'],))
                confirmed = await page()
                self.assertNotEqual(confirmed['tracks_revision'], draft['tracks_revision'])
                self.assertEqual(confirmed['downloadable'], 1)

    async def test_selection_api_and_manual_approvals_use_the_background_queue(self):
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
                slskd.enqueue.side_effect = queued_batch
                service.slskd = slskd
                db.set_settings({'max_inflight': 1})
                for track_id in [1, 2]:
                    details = (await client.get(f'/api/tracks/{track_id}')).json()
                    response = await client.post(f'/api/tracks/{track_id}/download', headers=headers,
                        json={'index': 0, 'revision': details['candidate_revision']})
                    self.assertEqual(response.status_code, 202)
                    self.assertEqual(response.json()['status'], 'approved')
                slskd.enqueue.assert_not_awaited()

                service.schedule(db.settings())
                await asyncio.gather(*service.submissions)
                self.assertEqual(db.get_track(1)['status'], 'queued')
                self.assertEqual(db.get_track(2)['status'], 'approved')
                self.assertEqual(slskd.enqueue.await_count, 1)

    async def test_paused_queue_accepts_find_bulk_and_manual_approval_until_resumed(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db, service = app.state.db, app.state.service
        db.import_playlist('Test', 'test', 'csv', [
            self.song, Track('Bulk Song', ['Artist']), Track('Manual Download', ['Artist']),
        ])
        candidates = rank_candidates(track_dict(), responses(), DEFAULT_SETTINGS)
        db.update(3, status='review', candidates=candidates, search_id='latest')
        service.slskd = AsyncMock()
        service.slskd.enqueue.side_effect = queued_batch
        service.slskd.search.return_value = ('fixture-search', [])
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                self.assertEqual((await client.post('/api/queue/pause')).status_code, 200)
                self.assertEqual((await client.post('/api/tracks/1/retry')).status_code, 200)
                batch = await client.post('/api/bulk', json={'track_ids': [2]})
                self.assertEqual(batch.status_code, 200)
                batch_id = batch.json()['id']
                plan = (await client.get(f'/api/bulk/{batch_id}')).json()
                confirmation = await client.post(f'/api/bulk/{batch_id}/confirm',
                    json={'approve_remaining': True, 'revision': plan['streaming_revision']})
                self.assertEqual(confirmation.status_code, 200)
                revision = (await client.get('/api/tracks/3')).json()['candidate_revision']
                response = await client.post('/api/tracks/3/download', json={'index': 0, 'revision': revision})
                self.assertEqual(response.status_code, 202)
                settings = (await client.get('/api/status')).json()['settings']
                self.assertTrue(settings['queue_paused'])
                self.assertFalse(settings['queue_running'])
                self.assertFalse(Database(db.path).settings()['queue_running'])
                service.slskd.enqueue.assert_not_awaited()
                service.slskd.search.assert_not_awaited()

                self.assertEqual((await client.post('/api/queue/resume')).status_code, 200)
                service.schedule(db.settings())
                await asyncio.gather(*service.jobs, *service.submissions)
                self.assertEqual(db.get_track(3)['status'], 'queued')
                self.assertFalse(db.settings()['queue_paused'])
                service.slskd.enqueue.assert_awaited_once()

    async def test_manual_approval_rejects_stale_candidate_revision(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db = app.state.db
        db.import_playlist('Test', 'test', 'csv', [self.song])
        first = rank_candidates(track_dict(), responses(), DEFAULT_SETTINGS)
        second = rank_candidates(track_dict(), responses(format='mp3', bitrate=320), DEFAULT_SETTINGS)
        db.update(1, status='review', search_id='first', candidates=first)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                old = (await client.get('/api/tracks/1')).json()['candidate_revision']
                db.update(1, search_id='second', candidates=second)
                stale = await client.post('/api/tracks/1/download', json={'index': 0, 'revision': old})
                self.assertEqual(stale.status_code, 400)
                self.assertEqual(db.get_track(1)['status'], 'review')
                self.assertIsNone(db.get_track(1)['selected'])
                new = (await client.get('/api/tracks/1')).json()['candidate_revision']
                approved = await client.post('/api/tracks/1/download', json={'index': 0, 'revision': new})
                self.assertEqual(approved.status_code, 202)
                self.assertEqual(approved.json()['selected'], second[0])

    async def test_review_explains_misses_and_accepts_an_edited_search(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db, service = app.state.db, app.state.service
        db.set_settings({'fast_search': True})
        service.slskd = AsyncMock()
        service.slskd.search.return_value = ('search-id', responses(length=184, title='Example Song Remix'))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                imported = await client.post('/api/import/csv', files={'files': ('set.csv',
                    b'title,artist,duration_ms\nExample Song,Example Artist,180000\nIncomplete,Example Artist,\n')})
                self.assertEqual(imported.json()['results'][0]['missing_duration'], 1)
                db.update(1, status='not_found')
                self.assertEqual((await client.post('/api/tracks/1/retry',
                    json={'query': '  Example Song FLAC  '})).status_code, 200)
                await service.process(db.claim_next())
                service.slskd.search.assert_awaited_once_with('Example Song FLAC', 15)
                track = (await client.get('/api/tracks/1')).json()
                candidate = track['candidates'][0]
                self.assertEqual(track['search_query'], 'Example Song FLAC')
                self.assertEqual(candidate['duration_delta'], 4)
                self.assertEqual(candidate['version_tokens'], ['remix'])
                self.assertTrue(candidate['free_slot'])
                self.assertFalse(candidate['strong'])
                await client.post('/api/tracks/1/retry', json={'query': ''})
                service.slskd.search.reset_mock()
                await service.process(db.claim_next())
                self.assertEqual(service.slskd.search.await_args_list, [
                    call('Example Artist Example Song', 7), call('Example Song', 15)])

    async def test_missing_files_can_be_replaced_but_offline_files_cannot(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db = app.state.db
        db.import_playlist('One', 'one', 'csv', [self.song])
        root = self.config.music_dirs[0]
        root.mkdir()
        path = root / 'song.flac'
        path.write_bytes(b'audio')
        db.update(1, status='downloaded', collection_state='verified', local_path=str(path))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                await client.post('/api/queue/pause')
                offline = root.rename(root.with_name('offline'))
                await client.post('/api/library/scan')
                self.assertEqual(db.get_track(1)['collection_state'], 'unavailable')
                self.assertEqual((await client.get('/api/tracks', params={'status': 'unavailable'})).json()['total'], 1)
                self.assertEqual((await client.post('/api/tracks/1/replace')).status_code, 400)
                offline.rename(root)
                with patch('app.library.File', return_value=None):
                    await client.post('/api/library/scan')
                self.assertEqual(db.get_track(1)['collection_state'], 'verified')
                path.unlink()
                await client.post('/api/library/scan')
                self.assertEqual(db.get_track(1)['collection_state'], 'missing')
                self.assertEqual(db.summary()['counts'].get('downloaded', 0), 0)
                self.assertEqual((await client.post('/api/tracks/1/replace')).status_code, 200)
                self.assertEqual(db.get_track(1)['status'], 'pending')
                self.assertTrue(db.settings()['queue_paused'])

    async def test_background_scans_reuse_tags_and_detect_a_removed_file(self):
        from app.main import create_app
        app = create_app(self.config)
        db = app.state.db
        db.import_playlist('One', 'one', 'csv', [self.song])
        root = self.config.music_dirs[0]
        root.mkdir()
        path = root / 'song.flac'
        path.write_bytes(b'audio')
        tags = SimpleNamespace(get={'title': [self.song.title], 'artist': self.song.artists}.get,
                               info=SimpleNamespace(length=180))
        loop = asyncio.get_running_loop()
        verified_twice, missing = asyncio.Event(), asyncio.Event()
        scans = 0

        def observe_scan(*args):
            nonlocal scans
            result = scan_library(*args)
            scans += 1
            state = db.get_track(1)['collection_state']
            if scans == 2 and state == 'verified':
                loop.call_soon_threadsafe(verified_twice.set)
            elif state == 'missing':
                loop.call_soon_threadsafe(missing.set)
            return result

        with (patch.object(app.state.service, 'start'),
              patch('app.main.SCAN_INTERVAL', 0.01),
              patch('app.main.scan_library', side_effect=observe_scan),
              patch('app.library.File', return_value=tags) as read_tags):
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(verified_twice.wait(), 2)
                read_tags.assert_called_once_with(path.resolve(), easy=True)
                path.unlink()
                await asyncio.wait_for(missing.wait(), 2)
        self.assertEqual(db.get_track(1)['local_path'], str(path.resolve()))

    async def test_preferences_revalidate_manual_choices_and_unconfirmed_bulk_sources(self):
        self.db.import_playlist('One', 'one', 'csv', [self.song, Track('Next Song', ['Example Artist'], duration_ms=180000)])
        self.db.queue(track_ids=[1])
        slskd = AsyncMock()
        slskd.search.return_value = ('search-id', responses() + responses('mp3', 320))
        service = QueueService(self.db, slskd)
        await service.process(self.db.claim_next())
        batch = self.db.prepare_bulk(TrackScope())
        manual_revision = self.db.get_track(1)['candidate_revision']
        streaming_revision = self.db.bulk_plan(batch['id'], 20, 0)['streaming_revision']
        self.db.set_settings({'quality': 'mp3'})
        with self.assertRaisesRegex(ValueError, 'file choices changed'):
            self.db.approve_candidate(1, 0, manual_revision)
        with self.assertRaisesRegex(ValueError, 'matches changed'):
            self.db.confirm_bulk(batch['id'], streaming_revision, approve_remaining=True)
        plan = self.db.bulk_plan(batch['id'], 20, 0)
        self.assertEqual(plan['items'][0]['bulk_best']['format'], 'mp3')
        self.assertIsNone(plan['items'][0]['bulk_fallback'])
        self.assertEqual([item['format'] for item in self.db.get_track(1)['candidates']], ['mp3'])
        self.db.set_settings({'quality': 'flac_mp3'})
        self.assertEqual([item['format'] for item in self.db.get_track(1)['candidates']], ['flac', 'mp3'])

    async def test_pause_during_a_library_scan_stays_in_effect(self):
        from app.main import create_app
        app = create_app(self.config, start_worker=False)
        db, service = app.state.db, app.state.service
        db.set_settings({'queue_running': True})
        started, release = Event(), Event()

        def held_scan(*_):
            started.set()
            release.wait(5)
            return {'matched': 0}

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'X-Local-Request': '1'}) as client:
                with patch('app.main.scan_library', side_effect=held_scan):
                    scan = asyncio.create_task(client.post('/api/library/scan'))
                    try:
                        self.assertTrue(await asyncio.to_thread(started.wait, 2))
                        self.assertTrue(service.dispatch_paused)
                        self.assertEqual((await client.post('/api/queue/pause')).status_code, 200)
                    finally:
                        release.set()
                        self.assertEqual((await scan).status_code, 200)

        self.assertFalse(service.dispatch_paused)
        self.assertTrue(db.settings()['queue_paused'])
        self.assertFalse(db.settings()['queue_running'])


class TransferTests(unittest.TestCase):
    def test_completed_failure_is_not_success(self):
        self.assertEqual(transfer_status({'state':'Completed, Errored'}),'failed')
        self.assertEqual(transfer_status({'state':'Completed, Succeeded'}),'downloaded')
        self.assertEqual(transfer_status({'state':272}),'failed')
        self.assertEqual(transfer_status({'state':48}),'downloaded')
        self.assertEqual(transfer_status({'state':'Completed, TimedOut','nextAttemptAt':'future'}),'queued')


if __name__=='__main__':
    unittest.main()
