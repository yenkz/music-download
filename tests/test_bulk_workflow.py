import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.db import Database
from app.models import Track, TrackScope
from app.service import QueueService
from app.slskd import DOWNLOAD_INTERRUPTED, REMOTE_ENQUEUE_TIMEOUT


BEST = {'filename': 'Song.flac', 'username': 'first', 'strong': True}
FALLBACK = {'filename': 'Song.mp3', 'username': 'second', 'strong': True}
UNCERTAIN = {'filename': 'Live Song.mp3', 'username': 'second', 'strong': False}


class BulkWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Database(Path(self.directory.name) / 'library.sqlite3')
        playlist = self.db.import_playlist('Liked Songs', 'spotify:liked-songs', 'spotify', [
            Track('Song One', ['Artist'], duration_ms=180000),
            Track('Song Two', ['Artist'], duration_ms=180000),
            Track('Different Song', ['Artist'], duration_ms=180000),
        ])
        self.scope = TrackScope(playlist_id=playlist['playlist_id'])

    def test_single_consent_approves_ready_and_new_strong_matches(self):
        batch_id = self.db.prepare_bulk(self.scope)['id']
        first = self.db.claim_next()['id']
        self.db.finish_search(first, status='review', candidates=[BEST, FALLBACK])
        second = self.db.claim_next()['id']
        plan = self.db.bulk_plan(batch_id, 20, 0)
        self.assertEqual((plan['ready'], plan['active_searches'], plan['queued_searches']), (1, 1, 1))
        self.assertIsNone(plan['revision'])
        self.assertIsNotNone(plan['streaming_revision'])
        self.assertEqual(self.db.bulk_count(self.scope), 0)
        self.assertEqual(self.db.library(scope=self.scope)['downloadable'], 0)
        with self.assertRaises(ValueError):
            self.db.confirm_bulk(batch_id, plan['streaming_revision'])

        self.db.set_settings({'queue_running': False})
        self.assertEqual(self.db.confirm_bulk(batch_id, plan['streaming_revision'], approve_remaining=True), 1)
        self.assertTrue(self.db.settings()['queue_running'])
        self.assertEqual(self.db.get_track(first)['selected'], BEST)
        self.db.finish_search(second, status='review', candidates=[BEST])
        third = self.db.claim_next()['id']
        self.db.finish_search(third, status='review', candidates=[UNCERTAIN])

        plan = self.db.bulk_plan(batch_id, 20, 0, attention=True)
        self.assertEqual((plan['confirmed_count'], plan['no_fallback'], plan['uncertain'], plan['listed_total']), (2, 1, 1, 2))
        self.assertEqual([item['status'] for item in plan['items']], ['approved', 'review'])
        self.assertIsNone(self.db.get_track(third)['selected'])

        # A new search on a finished track cannot borrow consent from its previous search.
        self.assertTrue(self.db.claim(third, ['review'], 'pending'))
        self.db.claim_next()
        self.db.finish_search(third, status='review', candidates=[BEST])
        self.assertEqual(self.db.get_track(third)['status'], 'review')

    def test_confirm_is_safe_if_last_search_finishes_before_click_arrives(self):
        self.assertEqual(self.db.bulk_count(self.scope, [1]), 1)
        self.assertEqual(self.db.bulk_count(TrackScope(query='Different'), [1]), 0)
        batch_id = self.db.prepare_bulk(self.scope, [1])['id']
        token = self.db.bulk_plan(batch_id, 20, 0)['streaming_revision']
        track = self.db.claim_next()
        self.db.finish_search(track['id'], status='review', candidates=[BEST])
        exact = self.db.bulk_plan(batch_id, 20, 0)
        self.assertIsNone(exact['streaming_revision'])
        self.assertIsNotNone(exact['revision'])
        self.assertEqual(self.db.confirm_bulk(batch_id, token, approve_remaining=True), 1)

    def test_exact_confirmation_detects_source_changes(self):
        batch_id = self.db.prepare_bulk(self.scope, [1])['id']
        track = self.db.claim_next()
        self.db.finish_search(track['id'], status='review', candidates=[BEST])
        first = self.db.bulk_plan(batch_id, 20, 0)['revision']
        self.db.update(track['id'], bulk_fallback=FALLBACK)
        with self.assertRaises(ValueError):
            self.db.confirm_bulk(batch_id, first)
        current = self.db.bulk_plan(batch_id, 20, 0)['revision']
        self.assertEqual(self.db.confirm_bulk(batch_id, current), 1)

    def test_prefers_fallback_from_a_different_peer(self):
        same_peer = BEST | {'filename': 'Second Copy.flac'}
        self.db.queue(track_ids=[1])
        track = self.db.claim_next()
        self.db.finish_search(track['id'], status='review', candidates=[BEST, same_peer, FALLBACK])
        self.assertEqual(self.db.get_track(1)['bulk_fallback'], FALLBACK)
        batch_id = self.db.prepare_bulk(self.scope, [1])['id']
        self.assertEqual(self.db.bulk_plan(batch_id, 20, 0)['items'][0]['bulk_fallback'], FALLBACK)

    def test_cancel_draft_preserves_manually_prioritized_searches(self):
        self.assertTrue(self.db.request_search(1))
        batch_id = self.db.prepare_bulk(self.scope)['id']
        self.assertTrue(self.db.request_search(2))
        self.db.cancel_bulk(batch_id)

        self.assertEqual([self.db.get_track(i)['status'] for i in range(1, 4)], ['pending', 'pending', 'ready'])
        self.assertEqual([self.db.claim_next()['id'], self.db.claim_next()['id']], [1, 2])
        self.assertIsNone(self.db.claim_next())
        self.assertIsNone(self.db.get_track(2)['bulk_batch_id'])


class BulkSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_soft_peer_target_counts_external_slots_and_allows_overflow(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [Track(f'Song {n}', ['Artist']) for n in range(1, 6)])
            for track_id, candidate in enumerate((BEST, BEST, BEST, FALLBACK, FALLBACK), start=1):
                db.update(track_id, status='approved', selected=candidate | {'filename': f'{track_id}.flac'})
            db.set_settings({'peer_slot_target': 2})
            slskd = AsyncMock()
            remote = {'id': 'outside', 'username': BEST['username'], 'state': 'InProgress'}
            transfers = [remote]
            slskd.downloads.side_effect = lambda **_: list(transfers)

            def enqueue(candidates, batch_id):
                files = [source | {'id': source['filename'], 'batchId': batch_id, 'state': 'Queued'}
                         for source in candidates]
                transfers.extend(files)
                return {'transfers': files}

            slskd.enqueue.side_effect = enqueue
            service = QueueService(db, slskd, download_slots=4)
            await service.sync()
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            self.assertEqual([[source['filename'] for source in call.args[0]] for call in slskd.enqueue.await_args_list],
                             [['4.flac', '5.flac'], ['1.flac']])
            await service.sync()
            self.assertEqual(service.slot_usage(db.summary()['counts']),
                             {'bridge': 3, 'external': 1, 'unconfirmed': 0, 'daemon_limit': 4})

            transfers.remove(remote)
            db.set_settings({'peer_slot_target': 1})
            await service.sync()
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            self.assertEqual([source['filename'] for source in slskd.enqueue.await_args.args[0]], ['2.flac'])
            self.assertEqual(db.active_count(), 4)
            self.assertEqual(db.get_track(3)['status'], 'approved')

    async def test_transfer_diagnostics_follow_the_matched_file_and_persist_timing(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [Track('Song', ['Artist'])])
            db.update(1, status='approved', selected=BEST)
            approved = db.get_track(1)
            self.assertIsNotNone(approved['stage_started_at'])
            db.start_submissions([(approved, BEST)], 'batch', 1)
            slskd = AsyncMock()
            queued = BEST | {'batchId': 'batch', 'id': 'file', 'state': 'Queued, Remotely', 'placeInQueue': 7}
            slskd.downloads.return_value = [queued]
            service = QueueService(db, slskd, download_slots=1)
            await service.sync()
            metrics = service.transfer_details(db.get_track(1))['transfer_diagnostics']
            self.assertEqual(metrics['queue_position'], 7)
            self.assertGreaterEqual(metrics['stage_seconds'], 0)
            self.assertNotIn('approval_to_first_byte_seconds', metrics)

            active = queued | {'state': 'InProgress', 'averageSpeed': 4096, 'bytesTransferred': 2048, 'percentComplete': 1}
            slskd.downloads.return_value = [active]
            with patch('app.db.time.time', return_value=approved['approved_at'] + 34):
                await service.sync()
            downloading = db.get_track(1)
            self.assertEqual(downloading['first_byte_at'], approved['approved_at'] + 34)

            active['percentComplete'] = 35
            restarted = QueueService(Database(db.path), slskd, download_slots=1)
            await restarted.sync()
            updated = db.get_track(1)
            self.assertEqual(updated['progress'], 35)
            self.assertEqual(updated['stage_started_at'], downloading['stage_started_at'])
            metrics = restarted.transfer_details(updated)['transfer_diagnostics']
            self.assertEqual(metrics['approval_to_first_byte_seconds'], 34)
            self.assertEqual(metrics['bytes_per_second'], 4096)
            self.assertNotIn('queue_position', metrics)

    async def test_next_slot_favors_available_peers(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [Track(f'Song {n}', ['Artist']) for n in range(1, 4)])
            available = BEST | {'username': 'third', 'free_slot': True}
            for track_id, candidate in enumerate((BEST | {'free_slot': True}, FALLBACK, available), start=1):
                db.update(track_id, status='approved', selected=candidate)
            slskd = AsyncMock()
            slskd.downloads.return_value = [{'username': BEST['username'], 'state': 'Queued, Remotely'}]
            slskd.enqueue.return_value = {'transfers': [{'filename': available['filename'], 'state': 'Queued'}]}
            service = QueueService(db, slskd, download_slots=2)
            await service.sync()
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            self.assertEqual(slskd.enqueue.await_args.args[0], [available])
            self.assertEqual([db.get_track(i)['status'] for i in range(1, 4)], ['approved', 'approved', 'queued'])

    async def test_peer_batches_keep_results_and_fallbacks_per_file(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [Track(f'Song {n}', ['Artist']) for n in range(1, 5)])
            rejected = BEST | {'filename': 'Rejected.flac'}
            timed_out = BEST | {'filename': 'Timed out.flac'}
            for track_id, candidate in enumerate((BEST, rejected, timed_out, FALLBACK), start=1):
                db.update(track_id, status='approved', selected=candidate, bulk_best=candidate, bulk_fallback=FALLBACK)
            slskd = AsyncMock()
            slskd.enqueue.side_effect = [
                {'transfers': [{'filename': BEST['filename'], 'state': 'Queued'},
                               {'filename': timed_out['filename'], 'state': 'Queued'}],
                 'failures': [{'filename': rejected['filename'], 'message': 'File unavailable'}]},
                {'transfers': [{'filename': FALLBACK['filename'], 'state': 'Queued'}]},
            ]
            service = QueueService(db, slskd, download_slots=4)
            service.schedule(db.settings() | {'search_workers': 1})
            await asyncio.gather(*service.submissions)
            first, second = [call.args for call in slskd.enqueue.await_args_list]
            self.assertEqual((first[0], second[0]), ([BEST, rejected, timed_out], [FALLBACK]))
            self.assertEqual(db.get_track(1)['batch_id'], db.get_track(3)['batch_id'])
            self.assertEqual((db.get_track(2)['status'], db.get_track(2)['selected']), ('approved', FALLBACK))

            slskd.downloads.return_value = [
                {'batchId': first[1], 'filename': timed_out['filename'], 'state': 'Completed, TimedOut',
                 'exception': f'{REMOTE_ENQUEUE_TIMEOUT} of 180 secs'},
                {'batchId': first[1], 'filename': BEST['filename'], 'state': 'Completed, Succeeded'},
                {'batchId': second[1], 'filename': FALLBACK['filename'], 'state': 'Queued'},
            ]
            await service.sync()
            self.assertEqual((db.get_track(1)['status'], db.get_track(3)['status']), ('downloaded', 'held'))
            self.assertEqual(db.get_track(3)['selected'], timed_out)
            slskd.downloads.return_value[0]['state'] = 'InProgress'
            await service.sync()
            self.assertEqual(db.get_track(3)['status'], 'downloading')
            self.assertEqual(slskd.enqueue.await_count, 2)

    async def test_bridge_waits_for_download_slots_used_by_other_transfers(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [
                Track('Approved song', ['Artist']), Track('Reviewed song', ['Artist']),
            ])
            db.update(1, status='approved', selected=BEST)
            db.update(2, status='review', candidates=[FALLBACK])
            slskd = AsyncMock()
            remote = {'state': 'Queued, Remotely'}
            slskd.downloads.return_value = [remote, {'state': 'InProgress'}]
            service = QueueService(db, slskd, download_slots=2)

            await service.sync()
            service.schedule(db.settings())
            self.assertEqual(db.get_track(1)['status'], 'approved')
            reviewed = await service.submit(2, 0, db.get_track(2)['candidate_revision'])
            self.assertEqual(reviewed['status'], 'approved')
            slskd.enqueue.assert_not_awaited()

            slskd.downloads.return_value = [remote, {'state': 'Completed, Succeeded'}]
            slskd.enqueue.side_effect = lambda candidates, _: {
                'transfers': [remote | {'filename': candidate['filename']} for candidate in candidates]}
            await service.sync()
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            approved = db.get_track(2)
            self.assertEqual(approved['status'], 'queued')
            self.assertEqual(db.get_track(1)['status'], 'approved')
            slskd.enqueue.assert_awaited_once()

            slskd.downloads.return_value = [remote | {'batchId': approved['batch_id'], 'filename': FALLBACK['filename']}]
            await service.sync()
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            self.assertEqual(db.get_track(1)['status'], 'queued')

    async def test_unmatched_duplicate_does_not_block_another_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [
                Track('Ambiguous Song', ['Artist']), Track('Next Song', ['Artist']),
            ])
            source = BEST | {'size': 100}
            other = FALLBACK | {'size': 200}
            db.update(1, status='approved', selected=source, bulk_best=source, bulk_fallback=other)
            db.update(2, status='approved', selected=other)
            db.set_settings({'queue_running': True})
            slskd = AsyncMock()
            slskd.downloads.return_value = []
            slskd.batch.return_value = None
            slskd.enqueue.side_effect = [
                {'failures': [{'filename': source['filename'], 'message': 'Download already in progress'}]},
                {'transfers': [other | {'state': 'InProgress'}]},
            ]
            service = QueueService(db, slskd, download_slots=1)

            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            held = db.get_track(1)
            self.assertEqual(held['status'], 'held')
            self.assertTrue(held['batch_id'])
            self.assertEqual(held['selected'], source)
            self.assertFalse(db.request_search(1))
            self.assertEqual(db.bulk_count(TrackScope(), [1]), 0)

            await service.sync()
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            self.assertEqual(db.get_track(2)['status'], 'downloading')
            self.assertEqual(db.get_track(1)['batch_id'], held['batch_id'])
            self.assertEqual(slskd.enqueue.await_count, 2)

    async def test_check_adopts_an_existing_active_transfer_without_submitting(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [Track('Existing Song', ['Artist'])])
            source = BEST | {'size': 100}
            db.update(1, status='approved', selected=source)
            slskd = AsyncMock()
            slskd.downloads.return_value = []
            slskd.batch.return_value = None
            slskd.enqueue.return_value = {
                'failures': [{'filename': source['filename'], 'message': 'Download already in progress'}]}
            service = QueueService(db, slskd, download_slots=1)
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            self.assertEqual(db.get_track(1)['status'], 'held')

            queued = source | {'id': 'existing-transfer', 'batchId': 'existing-batch', 'state': 'Queued, Remotely'}
            slskd.downloads.return_value = [queued | {'size': 101}]
            self.assertEqual((await service.recheck(1))['status'], 'held')
            self.assertEqual(service.available_download_slots, 0)

            restarted = QueueService(Database(db.path), slskd, download_slots=1)
            slskd.downloads.return_value = [queued]
            self.assertEqual((await restarted.recheck(1))['status'], 'queued')
            self.assertEqual(restarted.available_download_slots, 1)
            self.assertEqual(db.active_count(), 1)

            slskd.downloads.return_value = [queued | {'state': 'Completed, Succeeded', 'percentComplete': 100}]
            await restarted.sync()
            self.assertEqual(db.get_track(1)['status'], 'downloaded')
            self.assertEqual(db.get_track(1)['download_transfer_id'], queued['id'])
            slskd.enqueue.assert_awaited_once()

    async def test_sync_restores_late_downloads_after_enqueue_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [
                Track('Collected song', ['Artist']), Track('Queued song', ['Artist']), Track('Cancelled song', ['Artist']),
            ])
            error = 'Download failed to enqueue remotely after hard time limit of 180 secs'
            warning = f'Best source failed. Using the confirmed fallback. {error}'
            for track_id, batch_id in enumerate(('collected', 'queued', 'cancelled'), start=1):
                db.update(track_id, status='failed', batch_id=batch_id, error=error, bulk_warning=warning)
            with db.connect() as conn:
                conn.execute('ALTER TABLE tracks DROP COLUMN hold_reason')
            db = Database(db.path)
            self.assertEqual([db.get_track(i)['status'] for i in range(1, 4)], ['held'] * 3)
            slskd = AsyncMock()
            slskd.downloads.return_value = [
                {'batchId': 'collected', 'state': 'Completed, Succeeded', 'percentComplete': 100, 'removed': True},
                {'batchId': 'queued', 'state': 'Queued, Remotely'},
                {'batchId': 'cancelled', 'state': 'Completed, Cancelled', 'removed': True},
            ]
            service = QueueService(db, slskd)

            await service.sync()

            collected = db.get_track(1)
            self.assertEqual((collected['status'], collected['progress']), ('downloaded', 100))
            self.assertIsNone(collected['error'])
            self.assertIsNone(collected['bulk_warning'])
            self.assertEqual(db.get_track(2)['status'], 'queued')
            self.assertEqual(db.get_track(3)['status'], 'failed')
            slskd.downloads.assert_awaited_once_with(include_removed=True)
            slskd.enqueue.assert_not_awaited()

    async def test_sync_follows_downloads_resumed_without_a_batch_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [
                Track('Resumed song', ['Artist']), Track('Finished song', ['Artist']), Track('Unrelated song', ['Artist']),
            ])
            first = BEST | {'size': 100}
            second = first | {'filename': 'Finished.flac'}
            third = first | {'filename': 'Unrelated.flac'}
            for track_id, candidate in enumerate((first, second, third), start=1):
                db.update(track_id, status='failed' if track_id == 2 else 'queued',
                          batch_id=f'batch-{track_id}', selected=candidate, bulk_best=candidate, bulk_fallback=FALLBACK,
                          error=DOWNLOAD_INTERRUPTED if track_id == 2 else None)
            with db.connect() as conn:
                conn.execute('ALTER TABLE tracks DROP COLUMN hold_reason')
            db = Database(db.path)

            old = [
                candidate | {'batchId': f'batch-{track_id}', 'state': 'Completed, Errored', 'removed': True,
                             'exception': DOWNLOAD_INTERRUPTED, 'requestedAt': '2026-11-30T22:00:00',
                             'endedAt': '2026-11-30T22:28:40.8Z'}
                for track_id, candidate in enumerate((first, second, third), start=1)
            ]
            resumed = first | {'state': 'Queued, Remotely', 'requestedAt': '2026-11-30T22:28:43'}
            finished = second | {'state': 'Completed, Succeeded', 'percentComplete': 100, 'removed': True,
                                 'requestedAt': '2026-11-30T22:28:43'}
            unrelated = third | {'state': 'InProgress', 'size': 101, 'requestedAt': '2026-11-30T22:28:43'}
            history = [*old, resumed, finished, unrelated]
            slskd = AsyncMock()
            slskd.downloads.side_effect = lambda *, include_removed=False: history if include_removed else [resumed, unrelated]
            service = QueueService(db, slskd)

            await service.sync()

            self.assertEqual((db.get_track(1)['status'], db.get_track(1)['batch_id']), ('queued', 'batch-1'))
            self.assertEqual((db.get_track(2)['status'], db.get_track(2)['progress']), ('downloaded', 100))
            self.assertEqual((db.get_track(3)['status'], db.get_track(3)['error']), ('held', DOWNLOAD_INTERRUPTED))
            self.assertEqual(service.available_download_slots, service.download_slots - 1)

            resumed.update(state='Completed, Succeeded', percentComplete=100)
            await service.sync()

            self.assertEqual((db.get_track(1)['status'], db.get_track(1)['progress']), ('downloaded', 100))
            slskd.enqueue.assert_not_awaited()

    async def test_review_searches_continue_with_full_queue_and_reconciliation_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'library.sqlite3')
            db.import_playlist('Test', 'test', 'csv', [
                Track('Active file', ['Artist']), Track('New song', ['Artist'], duration_ms=180000),
            ])
            db.update(1, status='queued', batch_id='active-download')
            db.set_settings({'auto_download': True, 'max_inflight': 1})
            batch_id = db.prepare_bulk(TrackScope(), [2])['id']
            searched = asyncio.Event()
            reconciliation_failed = asyncio.Event()
            slskd = AsyncMock()

            async def failing_downloads(*, include_removed=False):
                reconciliation_failed.set()
                raise OSError('Fixture status unavailable')

            async def search(*_):
                searched.set()
                return 'search-1', []

            slskd.downloads.side_effect = failing_downloads
            slskd.search.side_effect = search
            service = QueueService(db, slskd)
            service.start()
            try:
                await asyncio.wait_for(asyncio.gather(searched.wait(), reconciliation_failed.wait()), timeout=2)
                plan = db.bulk_plan(batch_id, 20, 0)
                self.assertEqual((plan['searching'], plan['missing']), (0, 1))
                self.assertEqual(db.active_count(), 1)
                slskd.enqueue.assert_not_awaited()
            finally:
                await service.stop()
