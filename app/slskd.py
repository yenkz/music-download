import asyncio
import time
from urllib.parse import quote


DOWNLOAD_REQUEST_LIMIT = 2
REMOTE_ENQUEUE_TIMEOUT = 'Download failed to enqueue remotely after hard time limit'


class SlskdError(Exception):
    pass


class SubmissionRejected(SlskdError):
    """The server rejected the request before creating any download batch."""

    def __init__(self, message, *, allow_fallback=True):
        super().__init__(message)
        self.allow_fallback = allow_fallback


class Slskd:
    def __init__(self, config, client):
        self.config, self.client = config, client
        self.search_lock = asyncio.Lock()
        self.download_requests = asyncio.Semaphore(DOWNLOAD_REQUEST_LIMIT)

    async def request(self, method, path, **kwargs):
        if not self.config.slskd_api_key:
            raise SlskdError('slskd API key missing. Run python3 scripts/setup.py, then start slskd.')
        response = await self.client.request(method, self.config.slskd_url+'/api/v0/'+path,
            headers={'X-API-Key': self.config.slskd_api_key}, **kwargs)
        return response

    async def status(self):
        response = await self.request('GET', 'server')
        if response.status_code != 200:
            raise SlskdError(f'slskd returned HTTP {response.status_code}. Check the API key and slskd logs.')
        return response.json()

    async def search(self, text, seconds):
        # Serialize search creation to respect slskd's API limiter; two searches can collect responses concurrently.
        async with self.search_lock:
            for attempt in range(4):
                # slskd 0.26 uses milliseconds for searchTimeout.
                response = await self.request('POST', 'searches', json={'searchText': text, 'searchTimeout': seconds * 1000,
                    'fileLimit': 10000, 'responseLimit': 100, 'filterResponses': True}, timeout=30)
                if response.status_code == 429 and attempt < 3:
                    await asyncio.sleep(2 ** attempt)
                    continue
                if response.status_code != 200:
                    raise SlskdError(f'slskd search failed (HTTP {response.status_code}). Check its Soulseek connection.')
                break
        search = response.json()
        identity = search['id']
        deadline = time.monotonic() + seconds + 15
        try:
            while not search.get('isComplete') and time.monotonic() < deadline:
                await asyncio.sleep(1)
                response = await self.request('GET', 'searches/'+identity)
                response.raise_for_status()
                search = response.json()
            response = await self.request('GET', f'searches/{identity}/responses')
            response.raise_for_status()
            return identity, response.json()
        finally:
            # Results are persisted in our DB; don't leave thousands of old searches in slskd.
            try:
                await self.request('DELETE', 'searches/'+identity)
            except Exception:
                pass

    async def enqueue(self, candidates, batch_id):
        body = {'id': batch_id, 'username': candidates[0]['username'],
                'files': [{'filename': candidate['filename'], 'size': candidate['size']} for candidate in candidates]}
        for attempt in range(4):
            async with self.download_requests:
                response = await self.request('POST', 'transfers/downloads/batches', json=body, timeout=60)
            if response.status_code == 429 and attempt < 3:
                await asyncio.sleep(2 ** attempt)
                continue
            if response.status_code == 409:
                # Same UUID means the prior attempt reached slskd. Never create a second batch.
                return await self.batch(batch_id)
            if response.status_code in (400, 401, 403, 404, 429):
                raise SubmissionRejected(f'slskd rejected the download (HTTP {response.status_code}). Check slskd and its API credentials, then retry.',
                                         allow_fallback=False)
            if response.status_code not in (200, 201, 207):
                raise SlskdError(f'slskd enqueue returned HTTP {response.status_code}. Submission is held for reconciliation.')
            data = response.json()
            return (data.get('batch') or {}) | {'failures': data.get('failures') or []}

    async def batch(self, identity):
        response = await self.request('GET', 'transfers/downloads/batches/'+quote(identity, safe=''), timeout=10)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def downloads(self, *, include_removed=False):
        response = await self.request('GET', 'transfers/downloads', params={'includeRemoved': str(include_removed).lower()})
        response.raise_for_status()
        return [file for user in response.json() for directory in user.get('directories', []) for file in directory.get('files', [])]


def transfer_status(transfer):
    state = transfer.get('state', '')
    if isinstance(state, int):
        if state & 32:
            return 'downloaded'
        failed = bool(state & 16 and state & (64 | 128 | 256 | 512 | 1024))
        in_progress = bool(state & (4 | 8))
    else:
        state = state.casefold()
        if 'succeeded' in state:
            return 'downloaded'
        failed = 'completed' in state and any(s in state for s in ('cancelled', 'canceled', 'timedout', 'errored', 'rejected', 'aborted'))
        in_progress = any(s in state for s in ('inprogress', 'initializing'))
    if failed and not transfer.get('nextAttemptAt'):
        return 'failed'
    return 'downloading' if in_progress else 'queued'


def transfer_cancelled(transfer):
    state = transfer.get('state', '')
    return bool(state & 64) if isinstance(state, int) else 'canceled' in state.casefold() or 'cancelled' in state.casefold()
