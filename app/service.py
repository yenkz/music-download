import asyncio
import logging
import time
import uuid

from .matching import rank_candidates
from .slskd import SubmissionRejected, transfer_status


log = logging.getLogger(__name__)


class QueueService:
    def __init__(self, db, slskd):
        self.db, self.slskd = db, slskd
        self.jobs = set()
        self.task = None
        self.last_error = None
        self.submit_lock = asyncio.Lock()

    def start(self):
        self.db.recover_interrupted_searches()
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        for task in [self.task, *self.jobs]:
            if task:
                task.cancel()
        await asyncio.gather(*(task for task in [self.task, *self.jobs] if task), return_exceptions=True)

    async def run(self):
        last_sync = 0
        while True:
            try:
                if time.monotonic() - last_sync >= 5:
                    await self.sync()
                    last_sync = time.monotonic()
                settings = self.db.settings()
                active = len(self.db.active())
                if settings['queue_running'] and active + len(self.jobs) < settings['max_inflight']:
                    while len(self.jobs) < settings['search_workers'] and active + len(self.jobs) < settings['max_inflight']:
                        track = self.db.claim_next()
                        if not track:
                            break
                        task = asyncio.create_task(self.process(track))
                        self.jobs.add(task)
                        task.add_done_callback(self.jobs.discard)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                log.warning('Queue update failed: %s', type(exc).__name__)
            await asyncio.sleep(1)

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
            self.db.update(track['id'], candidates=candidates, search_id=search_id,
                status='review' if candidates else 'not_found', error=error)
            # Re-read settings so pausing prevents submission of searches already in flight.
            current = self.db.settings()
            if candidates and candidates[0]['strong'] and current['auto_download'] and current['queue_running']:
                await self.submit(track['id'], 0)
        except asyncio.CancelledError:
            # No submission can have occurred while status is searching.
            if self.db.get_track(track['id'])['status'] == 'searching':
                self.db.update(track['id'], status='pending')
            raise
        except Exception as exc:
            if self.db.get_track(track['id'])['status'] == 'searching':
                self.db.update(track['id'], status='failed', error=str(exc))

    async def submit(self, track_id, candidate_index):
        async with self.submit_lock:
            track = self.db.get_track(track_id)
            if not track or track['status'] != 'review':
                raise ValueError('This track is no longer awaiting review.')
            if not 0 <= candidate_index < len(track['candidates']):
                raise ValueError('Invalid candidate index.')
            if len(self.db.active()) >= self.db.settings()['max_inflight']:
                raise ValueError('The transfer queue is full. Wait for a download to finish.')
            if not self.db.claim(track_id, ['review'], 'submitting'):
                raise ValueError('This track has already been submitted.')
            candidate, batch_id = track['candidates'][candidate_index], str(uuid.uuid4())
            # Persist before sending. A crash or timeout is recovered using the SAME batch UUID.
            self.db.update(track_id, selected=candidate, batch_id=batch_id, error=None)
            try:
                batch = await self.slskd.enqueue(candidate, batch_id)
                self.apply_batch(track_id, batch)
            except SubmissionRejected as exc:
                self.db.update(track_id, status='failed', error=str(exc))
            except Exception as exc:
                self.db.update(track_id, error=f'Submission unconfirmed: {exc}. Reconciliation will check the same batch ID.')
            return self.db.get_track(track_id)

    def apply_transfer(self, track_id, transfer):
        status = transfer_status(transfer)
        self.db.update(track_id, status=status, progress=float(transfer.get('percentComplete') or 0),
            error=(transfer.get('exception') or 'Transfer failed; use Retry missing / failed.') if status == 'failed' else None)

    def apply_batch(self, track_id, batch):
        if batch is None:
            return
        if batch.get('failure'):
            self.db.update(track_id, status='failed', error=batch['failure'])
        elif batch.get('transfers'):
            self.apply_transfer(track_id, batch['transfers'][0])
        else:
            # Batch exists but an enqueue operation may still be running. Don't free the track for another download.
            self.db.update(track_id, error='Batch exists in slskd but has no transfer yet; held to prevent a duplicate. Inspect it in slskd.')

    async def sync(self):
        active = self.db.active()
        if not active:
            return
        transfers = await self.slskd.downloads()
        by_batch = {t.get('batchId'): t for t in transfers if t.get('batchId')}
        for track in active:
            batch_id = track['batch_id']
            if not batch_id:
                # Crash between claim and saving UUID: no network request was sent.
                self.db.update(track['id'], status='review', error='Interrupted before submission; choose a match again.')
                continue
            if batch_id in by_batch:
                self.apply_transfer(track['id'], by_batch[batch_id])
                continue
            batch = await self.slskd.batch(batch_id)
            if batch is not None:
                self.apply_batch(track['id'], batch)
            elif track['status'] == 'submitting' and track['selected'] and time.time() - track['updated_at'] > 90 and self.db.settings()['queue_running']:
                # UUID conflict protection makes a repeat safe, even if the first response was lost.
                try:
                    self.apply_batch(track['id'], await self.slskd.enqueue(track['selected'], batch_id))
                except SubmissionRejected as exc:
                    self.db.update(track['id'], status='failed', error=str(exc))
            else:
                # Missing history doesn't prove a transfer failed. Hold it rather than redownload it.
                if not track['error']:
                    self.db.update(track['id'], error='Transfer not found in slskd history; held to prevent a duplicate. Check slskd before retrying.')
        self.last_error = None
