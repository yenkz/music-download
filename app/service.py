import asyncio
import logging
import time
import uuid
from collections import Counter, defaultdict

import httpx

from .config import DEFAULT_DOWNLOAD_SLOTS
from .library import link_completed_downloads
from .matching import matching_preferences, search_matches
from .slskd import (DOWNLOAD_INTERRUPTED, DOWNLOAD_REQUEST_LIMIT, REMOTE_ENQUEUE_TIMEOUT,
                    SearchUnavailable, SlskdError, SubmissionRejected, transfer_cancelled, transfer_status)


log = logging.getLogger(__name__)
DOWNLOAD_BATCH_SIZE = 5
INTERACTIVE_STREAK_LIMIT = 3
SUBMISSION_REPLAY_DELAY = 90
FIRST_PASS_SECONDS = 7


def track_transfer(track, transfers):
    selected = track['selected']
    if selected:
        return next((transfer for transfer in transfers
                     if transfer.get('filename') == selected['filename']
                     and all(transfer.get(key) in (None, selected.get(key)) for key in ('username', 'size'))), None)
    if len(transfers) == 1:
        return transfers[0]


def transfer_source(transfer):
    return transfer.get('username'), transfer.get('filename'), transfer.get('size')


def transfer_key(transfer):
    return transfer.get('id') or (transfer.get('batchId'), transfer_source(transfer))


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
        self.transfer_changed = asyncio.Event()
        self.transfer_check_lock = asyncio.Lock()
        self.reconciling_transfers = False
        self.dispatch_paused = False
        self.uncertain_slots = set()
        self.interactive_search_streak = 0
        self.interactive_submission_streak = 0
        self.jobs = set()
        self.submissions = set()
        self.sending = {}
        self.occupied_peers = set()
        self.external_peer_counts = Counter()
        self.external_downloads = None
        self.transfer_samples = {}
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
            self.transfer_changed.clear()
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
            try:
                await asyncio.wait_for(self.transfer_changed.wait(), 5)
            except TimeoutError:
                pass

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
                if settings['queue_running'] and not self.dispatch_paused:
                    self.schedule(settings)
            except Exception as exc:
                self.last_error = str(exc)
                log.warning('Queue update failed: %s', type(exc).__name__)

    def transfer_limit(self, settings):
        return max(0, min(settings['max_inflight'], self.available_download_slots) - len(self.uncertain_slots))

    def slot_usage(self, counts):
        return {'bridge': sum(counts.get(status, 0) for status in ('submitting', 'queued', 'downloading')),
                'external': self.external_downloads, 'unconfirmed': len(self.uncertain_slots),
                'daemon_limit': self.download_slots}

    def transfer_details(self, track):
        if track is None:
            return None
        diagnostics = {}
        if track['stage_started_at'] is not None:
            diagnostics['stage_seconds'] = max(0, time.time() - track['stage_started_at'])
        if track['selected'] and track['approved_at'] is not None and track['first_byte_at'] is not None:
            diagnostics['approval_to_first_byte_seconds'] = max(0, track['first_byte_at'] - track['approved_at'])
        sample = self.transfer_samples.get(track['id'])
        if sample and track['active_transfer_id'] == sample.get('id') and track['status'] == transfer_status(sample):
            if track['status'] == 'downloading' and (sample.get('averageSpeed') or 0) > 0:
                diagnostics['bytes_per_second'] = sample['averageSpeed']
            if track['status'] == 'queued' and (sample.get('placeInQueue') or 0) > 0:
                diagnostics['queue_position'] = sample['placeInQueue']
        return track | {'transfer_diagnostics': diagnostics}

    def schedule(self, settings):
        if self.dispatch_paused:
            return
        capacity = 0 if self.reconciling_transfers else self.transfer_limit(settings) - self.db.active_count()
        target = settings['peer_slot_target']
        peer_counts = self.external_peer_counts.copy()
        if target and capacity > 0:
            peer_counts.update(self.db.active_peer_counts())
        while capacity > 0 and len(self.submissions) < DOWNLOAD_REQUEST_LIMIT:
            saturated = [peer for peer, slots in peer_counts.items() if target and slots >= target]
            approved = self.db.approval_group(min(DOWNLOAD_BATCH_SIZE, capacity), self.sending.values(), self.occupied_peers,
                prefer_interactive=self.interactive_submission_streak < INTERACTIVE_STREAK_LIMIT, saturated_peers=saturated)
            if not approved:
                break
            peer = approved[0]['selected']['username']
            if target and peer_counts[peer] < target:
                approved = approved[:target - peer_counts[peer]]
            selections = [(track, track['selected']) for track in approved]
            started = self.db.start_submissions(selections, str(uuid.uuid4()), self.transfer_limit(settings))
            self.launch_submission(started)
            peer_counts[peer] += len(started)
            self.interactive_submission_streak = self.interactive_submission_streak + 1 if started[0]['interactive'] else 0
            capacity -= len(started)

        while len(self.jobs) < settings['search_workers']:
            track = self.db.claim_next(prefer_interactive=self.interactive_search_streak < INTERACTIVE_STREAK_LIMIT)
            if not track:
                break
            self.start_job(self.jobs, self.process(track))
            self.interactive_search_streak = self.interactive_search_streak + 1 if track['interactive'] else 0

    async def process(self, track):
        try:
            settings = self.db.settings()
            title = track['title']
            custom_query = track.get('search_query')
            query = custom_query or f"{track['artists'][0]} {title}"
            seconds = settings['search_seconds']
            first_pass = min(FIRST_PASS_SECONDS, seconds - 1) if settings['fast_search'] and seconds > 5 and not custom_query else seconds
            search_id, responses = await self.slskd.search(query, first_pass)
            candidates, rejections = search_matches(track, responses, settings)
            error = None
            if first_pass < seconds and not (candidates and candidates[0]['strong']):
                try:
                    search_id, deeper_responses = await self.slskd.search(title, seconds)
                except (SlskdError, httpx.HTTPError):
                    if not candidates:
                        raise
                    error = 'The deeper search could not finish. Showing the saved first-pass matches.'
                else:
                    responses = responses + deeper_responses
                    candidates, rejections = search_matches(track, responses, settings)
            if not candidates:
                error = ('No Soulseek peers returned files for this search. Try again or increase the search time in Preferences.'
                         if not any(peer.get('files') for peer in responses)
                         else 'No results met the title, duration, and quality filters.')
            self.db.finish_search(track['id'], candidates=candidates, search_id=search_id,
                status='review' if candidates else 'not_found', error=error, rejections=rejections,
                searched_with=matching_preferences(settings), searched_duration=track['duration_ms'])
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

    async def submit(self, track_id, candidate_index, revision):
        track = self.db.approve_candidate(track_id, candidate_index, revision)
        self.wake()
        return track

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
                self.hold_transfer(track, 'submission', f'Submission unconfirmed: {exc}. Checking the original batch.')

    def hold_transfer(self, track, reason, message):
        self.db.hold_transfer(track, reason, message)
        if track['batch_id'] in self.sending:
            # Refresh daemon accounting before releasing the slot reserved for this request.
            self.uncertain_slots.add(track['id'])
            self.transfer_changed.set()

    def fail_transfer(self, track, message, *, use_fallback):
        fallback = track['bulk_fallback']
        if REMOTE_ENQUEUE_TIMEOUT.casefold() in message.casefold():
            # slskd 0.26.0 can report an enqueue timeout while the download is still alive.
            self.hold_transfer(track, 'enqueue_timeout', f'{message}. slskd may still finish this transfer.')
        elif message == DOWNLOAD_INTERRUPTED:
            self.check_cleared_transfers = True
            self.hold_transfer(track, 'interrupted', message)
        elif use_fallback and fallback and track['selected'] == track['bulk_best']:
            self.db.update(track['id'], active_batch=track['batch_id'], status='approved', selected=fallback,
                batch_id=None, active_transfer_id=None, hold_reason=None, progress=0, error=None,
                bulk_warning=f'Best source failed. Using the confirmed fallback. {message}')
        else:
            self.db.update(track['id'], active_batch=track['batch_id'], status='failed', error=message,
                hold_reason=None, active_transfer_id=None, interactive=0)

    def apply_transfer(self, track, transfer):
        status = transfer_status(transfer)
        if track['approved_at'] is not None and track['first_byte_at'] is None and (transfer.get('bytesTransferred') or 0) > 0:
            self.db.observe_first_byte(track)
        if status == 'failed':
            self.fail_transfer(track, transfer.get('exception') or 'Transfer failed.', use_fallback=not transfer_cancelled(transfer))
        else:
            progress = float(transfer.get('percentComplete') or 0)
            identity = transfer.get('id')
            if status in ('queued', 'downloading') and track['selected']:
                self.occupied_peers.add(track['selected']['username'])
            if (status, progress, None, identity) != (track['status'], track['progress'], track['error'], track['active_transfer_id']):
                settled = {'bulk_warning': None} if track['status'] == 'held' and status == 'downloaded' else {}
                self.db.update(track['id'], active_batch=track['batch_id'], status=status, progress=progress, error=None,
                    hold_reason=None, active_transfer_id=identity, interactive=0,
                    collection_state='finalizing' if status == 'downloaded' else None,
                    download_transfer_id=identity if status == 'downloaded' else None, **settled)

    def apply_batch(self, track, batch, *, owners=None):
        if batch is None:
            self.hold_transfer(track, 'submission', 'Submission unconfirmed. Checking the original batch.')
            return
        filename = (track['selected'] or {}).get('filename')
        failure = next((item.get('message') or 'Enqueue failed' for item in batch.get('failures', [])
                        if item.get('filename') == filename), None)
        if failure:
            if 'already in progress' in failure.casefold():
                self.hold_transfer(track, 'conflict', 'This file is already transferring in slskd. Checking the existing transfer.')
            else:
                self.fail_transfer(track, failure, use_fallback=True)
        elif transfer := track_transfer(track, batch.get('transfers', [])):
            if owners is not None:
                identity = transfer_key(transfer)
                if owners.get(identity, track['id']) != track['id']:
                    self.hold_transfer(track, 'conflict', 'This transfer is already tracked by the bridge.')
                    return
                owners[identity] = track['id']
            self.apply_transfer(track, transfer)
            return transfer
        elif track['hold_reason'] not in ('conflict', 'interrupted', 'enqueue_timeout'):
            self.hold_transfer(track, 'missing', 'The batch exists in slskd but this file has no transfer record.')

    async def recheck(self, track_id):
        track = self.db.get_track(track_id)
        if track is None:
            raise ValueError('Track not found.')
        if track['status'] == 'held':
            try:
                await self.sync(check_track_id=track_id)
            except Exception as exc:
                log.warning('Transfer check failed: %s', type(exc).__name__)
                raise ValueError('Could not check the existing transfer. Check the slskd connection and try again.') from exc
        return self.transfer_details(self.db.get_track(track_id))

    async def sync(self, *, check_track_id=None):
        async with self.transfer_check_lock:
            self.reconciling_transfers = True
            try:
                check_error = await self.sync_transfers(check_track_id)
            except Exception:
                self.available_download_slots = 0
                self.external_downloads = None
                self.transfer_samples = {}
                raise
            finally:
                self.reconciling_transfers = False
                self.wake()
            if check_error:
                raise check_error

    async def sync_transfers(self, check_track_id):
        reserved = self.uncertain_slots.copy()
        tracks = self.db.transfer_tracks()
        include_removed = check_track_id is not None or (self.check_cleared_transfers and bool(tracks))
        if include_removed:
            transfers = await self.slskd.downloads(include_removed=True)
        else:
            transfers = await self.slskd.downloads()
            unbatched = {transfer_source(t) for t in transfers if not t.get('batchId')}
            current_ids = {transfer.get('id') for transfer in transfers if transfer.get('id')}
            if any(track['selected'] and transfer_source(track['selected']) in unbatched
                   and track['active_transfer_id'] not in current_ids for track in tracks):
                transfers = await self.slskd.downloads(include_removed=True)

        self.check_cleared_transfers = False
        by_batch = defaultdict(list)
        by_id = {}
        latest_by_source = {}
        active_by_source = defaultdict(list)
        active_transfers = []
        active_transfer_ids = set()
        for transfer in transfers:
            by_batch[transfer.get('batchId')].append(transfer)
            identity = transfer.get('id')
            if identity:
                by_id[identity] = transfer
            source = transfer_source(transfer)
            requested = transfer.get('requestedAt')
            if requested and (source not in latest_by_source or requested > latest_by_source[source]['requestedAt']):
                latest_by_source[source] = transfer
            if transfer_status(transfer) in ('queued', 'downloading') and identity not in active_transfer_ids:
                active_transfers.append(transfer)
                active_by_source[source].append(transfer)
                if identity:
                    active_transfer_ids.add(identity)

        matched = {}
        owners = {track['active_transfer_id']: track['id'] for track in tracks if track['active_transfer_id']}
        missing = defaultdict(list)
        conflicts = []
        for track in tracks:
            batch_id = track['batch_id']
            if not batch_id:
                self.db.update(track['id'], status='review', hold_reason=None,
                               error='Interrupted before submission. Choose a match again.')
                continue
            transfer = by_id.get(track['active_transfer_id']) or track_transfer(track, by_batch.get(batch_id, []))
            resumed = resumed_transfer(track, transfer, latest_by_source)
            if resumed and owners.get(transfer_key(resumed), track['id']) == track['id']:
                transfer = resumed
            if transfer and owners.get(transfer_key(transfer), track['id']) == track['id']:
                owners[transfer_key(transfer)] = track['id']
                matched[track['id']] = transfer
                if batch_id not in self.sending:
                    self.apply_transfer(track, transfer)
            elif batch_id not in self.sending:
                if track['hold_reason'] == 'conflict':
                    conflicts.append(track)
                else:
                    missing[batch_id].append(track)

        # A duplicate enqueue has no transfer record under our UUID. Require one
        # unclaimed active transfer with the same peer, complete path, and size.
        for track in conflicts:
            source = transfer_source(track['selected'] or {})
            candidates = active_by_source[source] if all(source) else []
            if len(candidates) == 1 and candidates[0].get('id') and transfer_key(candidates[0]) not in owners:
                transfer = candidates[0]
                owners[transfer_key(transfer)] = track['id']
                matched[track['id']] = transfer
                self.apply_transfer(track, transfer)
            else:
                missing[track['batch_id']].append(track)

        # An unresolved hold remains visible in daemon listings. Query its
        # individual batch only to check it on request or verify a possible replay.
        settings = self.db.settings()
        can_replay = check_track_id is None and settings['queue_running'] and not self.dispatch_paused
        if check_track_id is not None:
            missing = {batch_id: group for batch_id, group in missing.items()
                       if any(track['id'] == check_track_id for track in group)}
        else:
            missing = {batch_id: group for batch_id, group in missing.items()
                       if any(track['status'] != 'held' for track in group)
                       or (can_replay and self.is_replayable(group, active_by_source))}

        lookups = asyncio.Semaphore(4)

        async def find_batch(batch_id):
            async with lookups:
                return await self.slskd.batch(batch_id)

        retries = []
        check_error = None
        results = await asyncio.gather(*(find_batch(batch_id) for batch_id in missing), return_exceptions=True)
        for (batch_id, group), batch in zip(missing.items(), results, strict=True):
            if batch_id in self.sending:
                continue
            lookup_failed = isinstance(batch, Exception)
            if lookup_failed:
                if any(track['id'] == check_track_id for track in group):
                    check_error = batch
            elif batch is not None:
                for track in group:
                    transfer = self.apply_batch(track, batch, owners=owners)
                    if transfer:
                        matched[track['id']] = transfer
                continue
            for track in group:
                if track['status'] == 'submitting':
                    self.hold_transfer(track, 'submission', 'Submission unconfirmed. Checking the original batch.')
                elif track['status'] != 'held':
                    self.hold_transfer(track, 'missing', 'The transfer is missing from slskd history. Check the existing transfer.')
            if can_replay and not lookup_failed and batch_id not in by_batch:
                retries.append((batch_id, group))

        # Count each daemon transfer once. Held records consume no capacity
        # unless a current download is independently visible in this snapshot.
        active_ids = self.db.active_ids()
        bridge_files = {transfer_key(transfer) for track_id, transfer in matched.items() if track_id in active_ids}
        self.occupied_peers = {t['username'] for t in active_transfers if t.get('username')}
        self.external_peer_counts = Counter(t.get('username') for t in active_transfers if transfer_key(t) not in bridge_files)
        self.external_downloads = self.external_peer_counts.total()
        self.available_download_slots = max(0, self.download_slots - self.external_downloads)
        self.transfer_samples = {track_id: transfer for track_id, transfer in matched.items()
                                 if transfer.get('id') and track_id in active_ids}
        self.uncertain_slots.difference_update(reserved)
        self.last_error = None

        settings = self.db.settings()
        if settings['queue_running'] and not self.dispatch_paused:
            for batch_id, group in retries:
                if len(self.submissions) >= DOWNLOAD_REQUEST_LIMIT:
                    break
                self.replay_submission(batch_id, group, settings, active_by_source)
        return check_error

    @staticmethod
    def is_replayable(tracks, active_by_source):
        now = time.time()
        return all(track['status'] == 'held' and track['hold_reason'] == 'submission'
                   and not track['submission_replays'] and track['submission_size'] == len(tracks)
                   and track['selected'] and not active_by_source.get(transfer_source(track['selected']))
                   and now - track['updated_at'] > SUBMISSION_REPLAY_DELAY for track in tracks)

    def replay_submission(self, batch_id, group, settings, active_by_source):
        tracks = [self.db.get_track(track['id']) for track in sorted(group, key=lambda track: track['id'])]
        if not all(track and track['batch_id'] == batch_id for track in tracks) or not self.is_replayable(tracks, active_by_source):
            return
        peer = tracks[0]['selected']['username']
        limit = self.transfer_limit(settings)
        if peer not in self.sending.values() and self.db.active_count() + len(tracks) <= limit:
            # A replay uses the original complete group and UUID, at most once.
            selections = [(track, track['selected']) for track in tracks]
            started = self.db.start_submissions(selections, batch_id, limit, replay=True)
            self.launch_submission(started)
