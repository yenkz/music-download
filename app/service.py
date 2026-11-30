import asyncio
import logging
import time
import uuid
from collections import defaultdict

from .config import DEFAULT_DOWNLOAD_SLOTS
from .library import link_completed_downloads
from .matching import rank_candidates
from .slskd import (DOWNLOAD_INTERRUPTED, DOWNLOAD_REQUEST_LIMIT, REMOTE_ENQUEUE_TIMEOUT,
                    SearchUnavailable, SubmissionRejected, transfer_cancelled, transfer_status)


log = logging.getLogger(__name__)
DOWNLOAD_BATCH_SIZE = 5


def track_transfer(track, transfers):
    selected = track['selected']
    if selected:
        return next((transfer for transfer in transfers if transfer.get('filename') == selected['filename']), None)
    if len(transfers) == 1:
        return transfers[0]


def transfer_source(transfer):
    return transfer.get('username'), transfer.get('filename'), transfer.get('size')


def resumed_transfer(track, original, latest_by_source):
    # slskd restores interrupted downloads with a new transfer ID and no batch ID.
    # Require the old batch's shutdown record and the same peer, path, and size.
    if not (original and original.get('removed') and original.get('exception') == DOWNLOAD_INTERRUPTED):
        return None
    latest = latest_by_source.get(transfer_source(track['selected'] or {}))
    ended = (original.get('endedAt') or '').removesuffix('Z')
    if latest and not latest.get('batchId') and ended and latest['requestedAt'].removesuffix('Z') > ended:
        return latest


class QueueService:
    def __init__(self, db, slskd, *, download_slots=DEFAULT_DOWNLOAD_SLOTS, downloads_dir=None, completion_dir=None):
        self.db, self.slskd = db, slskd
        self.download_slots = download_slots
        self.downloads_dir, self.completion_dir = downloads_dir, completion_dir
        self.available_download_slots = download_slots
        self.check_cleared_transfers = True
        self.queue_changed = asyncio.Event()
        self.jobs = set()
        self.submissions = set()
        self.sending = {}
        self.occupied_peers = set()
        self.task = None
        self.sync_task = None
        self.last_error = None

    def start(self):
        self.db.recover_interrupted_searches()
        self.available_download_slots = 0
        self.wake()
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
            self.wake()
            if self.downloads_dir and self.completion_dir:
                try:
                    await asyncio.to_thread(link_completed_downloads, self.db, self.downloads_dir, self.completion_dir)
                except Exception as exc:
                    log.warning('Could not link completed downloads: %s', type(exc).__name__)
            await asyncio.sleep(5)

    def wake(self):
        self.queue_changed.set()

    def start_job(self, jobs, coroutine):
        task = asyncio.create_task(coroutine)
        jobs.add(task)

        def finished(task):
            jobs.discard(task)
            self.wake()

        task.add_done_callback(finished)
        return task

    async def run(self):
        while True:
            await self.queue_changed.wait()
            self.queue_changed.clear()
            try:
                settings = self.db.settings()
                if settings['queue_running']:
                    self.schedule(settings)
            except Exception as exc:
                self.last_error = str(exc)
                log.warning('Queue update failed: %s', type(exc).__name__)

    def transfer_limit(self, settings):
        return min(settings['max_inflight'], self.available_download_slots)

    def schedule(self, settings):
        capacity = self.transfer_limit(settings) - self.db.active_count()
        while capacity > 0 and len(self.submissions) < DOWNLOAD_REQUEST_LIMIT:
            approved = self.db.approval_group(min(DOWNLOAD_BATCH_SIZE, capacity), self.sending.values(), self.occupied_peers)
            if not approved:
                break
            selections = [(track, track['selected']) for track in approved]
            started = self.db.start_submissions(selections, str(uuid.uuid4()), self.transfer_limit(settings))
            self.launch_submission(started)
            capacity -= len(started)

        while len(self.jobs) < settings['search_workers']:
            track = self.db.claim_next()
            if not track:
                break
            self.start_job(self.jobs, self.process(track))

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
            self.db.finish_search(track['id'], candidates=candidates, search_id=search_id,
                status='review' if candidates else 'not_found', error=error)
        except SearchUnavailable:
            try:
                await asyncio.sleep(5)
            finally:
                self.db.recover_interrupted_searches(track['id'])
        except asyncio.CancelledError:
            # No submission can have occurred while status is searching.
            self.db.recover_interrupted_searches(track['id'])
            raise
        except Exception as exc:
            self.db.finish_search(track['id'], status='failed', error=str(exc))

    async def submit(self, track_id, candidate_index):
        track = self.db.get_track(track_id)
        if not track or track['status'] != 'review':
            raise ValueError('This track is no longer awaiting review.')
        if not 0 <= candidate_index < len(track['candidates']):
            raise ValueError('Invalid candidate index.')
        started = self.begin_submission(track, track['candidates'][candidate_index])
        await self.launch_submission([started])
        return self.db.get_track(track_id)

    def begin_submission(self, track, candidate):
        # Claim the slot and persist the UUID before sending a request.
        return self.db.start_submissions([(track, candidate)], str(uuid.uuid4()), self.transfer_limit(self.db.settings()))[0]

    def launch_submission(self, tracks):
        batch_id = tracks[0]['batch_id']
        self.sending[batch_id] = tracks[0]['selected']['username']
        task = self.start_job(self.submissions, self.send(tracks))
        task.add_done_callback(lambda _: self.sending.pop(batch_id, None))
        return task

    async def send(self, tracks):
        batch_id = tracks[0]['batch_id']
        try:
            batch = await self.slskd.enqueue([track['selected'] for track in tracks], batch_id)
            for track in tracks:
                self.apply_batch(track, batch)
        except SubmissionRejected as exc:
            for track in tracks:
                self.fail_transfer(track, str(exc), use_fallback=exc.allow_fallback)
        except Exception as exc:
            for track in tracks:
                self.db.update(track['id'], active_batch=batch_id,
                    error=f'Submission unconfirmed: {exc}. Reconciliation will check the same batch ID.')

    def fail_transfer(self, track, message, *, use_fallback):
        fallback = track['bulk_fallback']
        if REMOTE_ENQUEUE_TIMEOUT.casefold() in message.casefold():
            # slskd 0.26.0 can report an enqueue timeout while the download is still alive.
            self.db.update(track['id'], active_batch=track['batch_id'], status='failed',
                error=f'{message}. slskd may still finish this transfer. Check it before retrying.')
        elif message == DOWNLOAD_INTERRUPTED:
            self.check_cleared_transfers = True
            self.db.update(track['id'], active_batch=track['batch_id'], status='failed', error=message)
        elif use_fallback and fallback and track['selected'] == track['bulk_best']:
            self.db.update(track['id'], active_batch=track['batch_id'], status='approved', selected=fallback,
                batch_id=None, progress=0, error=None, bulk_warning=f'Best source failed. Using the confirmed fallback. {message}')
        else:
            self.db.update(track['id'], active_batch=track['batch_id'], status='failed', error=message)

    def apply_transfer(self, track, transfer):
        status = transfer_status(transfer)
        if status == 'failed':
            self.fail_transfer(track, transfer.get('exception') or 'Transfer failed.', use_fallback=not transfer_cancelled(transfer))
        else:
            progress = float(transfer.get('percentComplete') or 0)
            if status in ('queued', 'downloading') and track['selected']:
                self.occupied_peers.add(track['selected']['username'])
            if (status, progress, None) != (track['status'], track['progress'], track['error']):
                self.db.update(track['id'], active_batch=track['batch_id'], status=status, progress=progress, error=None,
                    download_transfer_id=transfer.get('id') if status == 'downloaded' else None)

    def apply_batch(self, track, batch):
        if batch is None:
            return
        filename = (track['selected'] or {}).get('filename')
        failure = next((item.get('message') or 'Enqueue failed' for item in batch.get('failures', [])
                        if item.get('filename') == filename), None)
        if failure:
            if 'already in progress' in failure.casefold():
                self.db.update(track['id'], active_batch=track['batch_id'],
                    error='This file is already transferring in slskd. Check the existing transfer.')
            else:
                self.fail_transfer(track, failure, use_fallback=True)
        elif transfer := track_transfer(track, batch.get('transfers', [])):
            self.apply_transfer(track, transfer)
        elif not track['error']:
            self.db.update(track['id'], active_batch=track['batch_id'],
                error='Batch exists in slskd but this file has no transfer yet. Check slskd for details.')

    async def sync(self):
        timed_out = self.db.timed_out_transfers()
        interrupted = self.db.interrupted_transfers()
        include_removed = self.check_cleared_transfers and bool(timed_out or interrupted or self.db.active_count())
        if include_removed:
            transfers = await self.slskd.downloads(include_removed=True)
        else:
            transfers = await self.slskd.downloads()
            unbatched = {transfer_source(t) for t in transfers if not t.get('batchId')}
            if any(transfer_source(track['selected'] or {}) in unbatched for track in self.db.active() + interrupted):
                transfers = await self.slskd.downloads(include_removed=True)

        self.check_cleared_transfers = False
        by_batch = defaultdict(list)
        latest_by_source = {}
        for transfer in transfers:
            by_batch[transfer.get('batchId')].append(transfer)
            source = transfer_source(transfer)
            requested = transfer.get('requestedAt')
            if requested and (source not in latest_by_source or requested > latest_by_source[source]['requestedAt']):
                latest_by_source[source] = transfer

        for track in interrupted:
            original = track_transfer(track, by_batch.get(track['batch_id'], []))
            transfer = resumed_transfer(track, original, latest_by_source)
            if transfer and (status := transfer_status(transfer)) != 'failed':
                self.db.recover_failed_transfer(track, status, float(transfer.get('percentComplete') or 0),
                    download_transfer_id=transfer.get('id') if status == 'downloaded' else None)
        for track in timed_out:
            transfer = track_transfer(track, by_batch.get(track['batch_id'], []))
            if transfer and (status := transfer_status(transfer)) != 'failed':
                self.db.recover_failed_transfer(track, status, float(transfer.get('percentComplete') or 0),
                    download_transfer_id=transfer.get('id') if status == 'downloaded' else None)

        bridge_files = set()
        missing = defaultdict(list)
        for track in self.db.active():
            batch_id = track['batch_id']
            transfer = track_transfer(track, by_batch.get(batch_id, [])) if batch_id else None
            transfer = resumed_transfer(track, transfer, latest_by_source) or transfer
            if transfer:
                bridge_files.add((transfer.get('batchId'), transfer_source(transfer)))
            if batch_id in self.sending:
                continue
            if not batch_id:
                # Crash between claim and saving UUID: no network request was sent.
                self.db.update(track['id'], status='review', error='Interrupted before submission; choose a match again.')
                continue
            if transfer:
                self.apply_transfer(track, transfer)
            else:
                missing[batch_id].append(track)
        active_transfers = [t for t in transfers if transfer_status(t) in ('queued', 'downloading')]
        self.occupied_peers = {t['username'] for t in active_transfers if t.get('username')}
        other_downloads = sum((t.get('batchId'), transfer_source(t)) not in bridge_files for t in active_transfers)
        self.available_download_slots = max(0, self.download_slots - other_downloads)
        self.wake()

        lookups = asyncio.Semaphore(4)

        async def reconcile_batch(batch_id, tracks):
            async with lookups:
                batch = await self.slskd.batch(batch_id)
            if batch_id in self.sending:
                return
            if batch is not None:
                for track in tracks:
                    self.apply_batch(track, batch)
                return
            settings = self.db.settings()
            retryable = batch_id not in by_batch and all(
                track['status'] == 'submitting' and track['selected'] and time.time() - track['updated_at'] > 90
                for track in tracks)
            if retryable and settings['queue_running'] and self.db.active_count() <= self.transfer_limit(settings):
                if len(self.submissions) < DOWNLOAD_REQUEST_LIMIT and tracks[0]['selected']['username'] not in self.sending.values():
                    # The same UUID makes a repeat safe even when the first response was lost.
                    self.launch_submission(tracks)
                return
            for track in tracks:
                if not track['error']:
                    self.db.update(track['id'], active_batch=batch_id,
                        error='Transfer not found in slskd history; held to prevent a duplicate. Check slskd before retrying.')

        results = await asyncio.gather(*(reconcile_batch(batch_id, tracks) for batch_id, tracks in missing.items()),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                raise result
        self.wake()
        self.last_error = None
