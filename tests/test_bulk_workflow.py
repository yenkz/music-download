import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from app.db import Database
from app.models import Track, TrackScope
from app.service import QueueService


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


class BulkSchedulingTests(unittest.IsolatedAsyncioTestCase):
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
            with self.assertRaisesRegex(ValueError, 'queue is full'):
                await service.submit(2, 0)
            slskd.enqueue.assert_not_awaited()

            slskd.downloads.return_value = [remote, {'state': 'Completed, Succeeded'}]
            slskd.enqueue.return_value = {'transfers': [remote]}
            await service.sync()
            service.schedule(db.settings())
            await asyncio.gather(*service.submissions)
            approved = db.get_track(1)
            self.assertEqual(approved['status'], 'queued')
            slskd.enqueue.assert_awaited_once()

            slskd.downloads.return_value = [remote | {'batchId': approved['batch_id']}]
            await service.sync()
            reviewed = await service.submit(2, 0)
            self.assertEqual(reviewed['status'], 'queued')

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

            async def failing_downloads():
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
