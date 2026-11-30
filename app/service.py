import asyncio
import logging
import time
import uuid

from .config import DEFAULT_DOWNLOAD_SLOTS
from .matching import rank_candidates
from .slskd import SubmissionRejected, transfer_cancelled, transfer_status


log = logging.getLogger(__name__)


class QueueService:
    def __init__(self, db, slskd, *, download_slots=DEFAULT_DOWNLOAD_SLOTS):
        self.db, self.slskd = db, slskd
        self.download_slots = download_slots
        self.available_download_slots = download_slots
        self.check_cleared_transfers = True
        self.jobs = set()
        self.auto_searches = set()
        self.submissions = set()
        self.sending = set()
        self.task = None
        self.sync_task = None
        self.last_error = None

    def start(self):
        self.db.recover_interrupted_searches()
        self.available_download_slots = 0
        self.task = asyncio.create_task(self.run())
        self.sync_task = asyncio.create_task(self.reconcile())

    async def stop(self):
        tasks = [task for task in (self.task, self.sync_task, *self.jobs, *self.submissions) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def reconcile(self):
        while True:
            try:
                await self.sync()
            except Exception as exc:
                self.available_download_slots = 0
                self.last_error = str(exc)
                log.warning('Transfer reconciliation failed: %s', type(exc).__name__)
            await asyncio.sleep(5)

    async def run(self):
        while True:
            try:
                settings = self.db.settings()
                if settings['queue_running']:
                    self.schedule(settings)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                log.warning('Queue update failed: %s', type(exc).__name__)
            await asyncio.sleep(1)

    def transfer_limit(self, settings):
        return min(settings['max_inflight'], self.available_download_slots)

    def schedule(self, settings):
        workers = settings['search_workers']
        capacity = self.transfer_limit(settings) - self.db.active_count() - len(self.auto_searches)
        while capacity > 0 and len(self.submissions) < workers:
            approved = self.db.approval_next()
            if not approved:
                break
            track = self.begin_submission(approved, approved['selected'])
            task = asyncio.create_task(self.send(track))
            self.submissions.add(task)
            task.add_done_callback(self.submissions.discard)
            capacity -= 1

        while len(self.jobs) < workers:
            track = self.db.claim_next(review_only=settings['auto_download'] and capacity <= 0)
            if not track:
                break
            task = asyncio.create_task(self.process(track))
            self.jobs.add(task)
            task.add_done_callback(self.jobs.discard)
            if settings['auto_download'] and not track['review_only']:
                self.auto_searches.add(task)
                task.add_done_callback(self.auto_searches.discard)
                capacity -= 1

    async def process(self, track):
        try:
            settings = self.db.settings()
            artist = track['artists'][0]
            search_id, responses = await self.slskd.search(artist+' '+track['title'], settings['search_seconds'])
            candidates = rank_candidates(track, responses, settings)
            error = None
            if not candidates:
                error = ('No Soulseek peers returned files for this search. Try again or increase the search time in Preferences.'
                         if not any(peer.get('files') for peer in responses)
                         else 'No results met the title, duration, and quality filters.')
            auto_candidate = self.db.finish_search(track['id'], candidates=candidates, search_id=search_id,
                status='review' if candidates else 'not_found', error=error)
            # Re-read settings so pausing prevents submission of searches already in flight.
            current = self.db.settings()
            if auto_candidate and current['auto_download'] and current['queue_running']:
                await self.submit(track['id'], 0, automatic=True)
        except asyncio.CancelledError:
            # No submission can have occurred while status is searching.
            if self.db.get_track(track['id'])['status'] == 'searching':
                self.db.update(track['id'], status='pending')
            raise
        except Exception as exc:
            self.db.finish_search(track['id'], status='failed', error=str(exc))

    async def submit(self, track_id, candidate_index, *, automatic=False):
        track = self.db.get_track(track_id)
        if not track or track['status'] != 'review':
            raise ValueError('This track is no longer awaiting review.')
        if not 0 <= candidate_index < len(track['candidates']):
            raise ValueError('Invalid candidate index.')
        await self.send(self.begin_submission(track, track['candidates'][candidate_index], automatic=automatic))
        return self.db.get_track(track_id)

    def begin_submission(self, track, candidate, *, automatic=False):
        # Claim the slot and persist the UUID before sending a request.
        return self.db.start_submission(track, candidate, str(uuid.uuid4()), self.transfer_limit(self.db.settings()), automatic=automatic)

    async def send(self, track):
        batch_id = track['batch_id']
        self.sending.add(batch_id)
        try:
            self.apply_batch(track, await self.slskd.enqueue(track['selected'], batch_id))
        except SubmissionRejected as exc:
            self.fail_transfer(track, str(exc), use_fallback=exc.allow_fallback)
        except Exception as exc:
            self.db.update(track['id'], active_batch=batch_id,
                error=f'Submission unconfirmed: {exc}. Reconciliation will check the same batch ID.')
        finally:
            self.sending.discard(batch_id)

    def fail_transfer(self, track, message, *, use_fallback):
        fallback = track['bulk_fallback']
        if use_fallback and fallback and track['selected'] == track['bulk_best']:
            self.db.update(track['id'], active_batch=track['batch_id'], status='approved', selected=fallback,
                batch_id=None, progress=0, error=None, bulk_warning=f'Best source failed. Using the confirmed fallback. {message}')
        else:
            self.db.update(track['id'], active_batch=track['batch_id'], status='failed', error=message)

    def apply_transfer(self, track, transfer):
        status = transfer_status(transfer)
        if status == 'failed':
            self.fail_transfer(track, transfer.get('exception') or 'Transfer failed.', use_fallback=not transfer_cancelled(transfer))
        else:
            self.db.update(track['id'], active_batch=track['batch_id'], status=status,
                progress=float(transfer.get('percentComplete') or 0), error=None)

    def apply_batch(self, track, batch):
        if batch is None:
            return
        if batch.get('transfers'):
            self.apply_transfer(track, batch['transfers'][0])
        elif failure := batch.get('failure'):
            if 'already in progress' in failure.casefold():
                self.db.update(track['id'], active_batch=track['batch_id'],
                    error='This file is already transferring in slskd. Check the existing transfer.')
            else:
                self.fail_transfer(track, failure, use_fallback=True)
        elif not track['error']:
            # Batch exists but an enqueue operation may still be running. Don't free the track for another download.
            self.db.update(track['id'], active_batch=track['batch_id'],
                error='Batch exists in slskd but has no transfer yet. Check slskd for details.')

    async def sync(self):
        timed_out = self.db.timed_out_transfers()
        if self.check_cleared_transfers and timed_out:
            transfers = await self.slskd.downloads(include_removed=True)
        else:
            transfers = await self.slskd.downloads()
        by_batch = {t.get('batchId'): t for t in transfers if t.get('batchId')}
        # slskd 0.26.0 can continue a download after its enqueue timer expires.
        for track in timed_out:
            transfer = by_batch.get(track['batch_id'])
            if transfer and (status := transfer_status(transfer)) != 'failed':
                self.db.recover_timed_out_transfer(track, status, float(transfer.get('percentComplete') or 0))
        self.check_cleared_transfers = False

        active = self.db.active()
        bridge_batches = {track['batch_id'] for track in active if track['batch_id']}
        # Remote queues hold slskd slots. Bridge batches already count toward active_count().
        other_downloads = sum(t.get('batchId') not in bridge_batches and transfer_status(t) in ('queued', 'downloading')
                              for t in transfers)
        self.available_download_slots = max(0, self.download_slots - other_downloads)
        for track in active:
            batch_id = track['batch_id']
            if batch_id in self.sending:
                continue
            if not batch_id:
                # Crash between claim and saving UUID: no network request was sent.
                self.db.update(track['id'], status='review', error='Interrupted before submission; choose a match again.')
                continue
            if batch_id in by_batch:
                self.apply_transfer(track, by_batch[batch_id])
                continue
            batch = await self.slskd.batch(batch_id)
            if batch is not None:
                self.apply_batch(track, batch)
            elif (track['status'] == 'submitting' and track['selected'] and time.time() - track['updated_at'] > 90
                  and (settings := self.db.settings())['queue_running'] and self.db.active_count() <= self.transfer_limit(settings)):
                # UUID conflict protection makes a repeat safe, even if the first response was lost.
                await self.send(track)
            else:
                # Missing history doesn't prove a transfer failed. Hold it rather than redownload it.
                if not track['error']:
                    self.db.update(track['id'], active_batch=batch_id,
                        error='Transfer not found in slskd history; held to prevent a duplicate. Check slskd before retrying.')
        self.last_error = None
