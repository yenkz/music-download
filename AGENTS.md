# Playlist Bridge maintenance

[README.md](README.md) is the user-facing setup and workflow guide. Keep it in sync when a change affects onboarding, controls, or defaults.

## Technology choices

| Component | Choice and role |
| --- | --- |
| Browser UI | Plain HTML, CSS, and JavaScript in [app/static/](app/static/), served by the same process as the API. There is no separate frontend build. |
| Application | Python 3.14 in Docker, with FastAPI and Pydantic for HTTP routes and input validation, Uvicorn as the server, and asyncio and HTTPX for background jobs and service calls. Native development uses Python 3.11 or newer. [Dockerfile](Dockerfile) · [requirements.txt](requirements.txt) · [app/main.py](app/main.py) |
| State | Python's `sqlite3` stores the shared library, playlist membership, preferences, and queue state in `data/app/library.sqlite3`. WAL mode and transactional claims let the UI and background jobs work against one local database. The optional genre catalog is a separate SQLite file. [app/db.py](app/db.py) · [app/genre_catalog.py](app/genre_catalog.py) |
| Integrations | The bridge imports metadata from CSV or the Spotify Web API using PKCE. slskd 0.26.2 handles the Soulseek session, peer searches, and file transfers. Mutagen reads audio tags for scanning and renaming. [app/importers.py](app/importers.py) · [app/spotify.py](app/spotify.py) · [app/slskd.py](app/slskd.py) · [app/library.py](app/library.py) |
| Deployment | Docker Compose runs `bridge`, `slskd`, and the network-disabled `download-renamer`, plus a one-shot helper that prepares the daemon's state volume. `make local` runs the bridge in a local virtual environment and starts its companion services in Docker. [compose.yaml](compose.yaml) · [Makefile](Makefile) · [scripts/setup.py](scripts/setup.py) |

## Architecture

```mermaid
flowchart LR
    Browser["Browser on loopback"] --> Bridge["FastAPI and queue worker"]
    Bridge --> Library[("Library SQLite")]
    Bridge -->|Search and transfer API| Daemon["slskd"]
    Daemon <-->|Searches and transfers| Peers["Soulseek network"]
    Daemon --> History[("slskd-data volume")]
    Daemon -->|DownloadFileComplete| Pending["Pending completion event"]
    Pending --> Renamer["Offline tag-based renamer"]
    Renamer -->|Final path and transfer ID| Bridge
```

- **Import and identity.** `importers.py`, `spotify.py`, and `liked_import.py` feed playlist metadata into `db.py`. `genre_enrichment.py` fills metadata in the background. Playlists share queue state through one track record. Preserve Spotify ID and ISRC matching, and keep known conflicting ISRCs separate when using the fallback of normalized title, full artist list, and duration within two seconds.
- **Search and ranking.** `service.py` atomically claims pending tracks and searches for the primary artist plus title. The optional fast first pass searches again by title for unresolved tracks. `slskd.py` serializes search creation, allows response collection to overlap, and waits for the daemon to finalize results. It passes the time in milliseconds and currently requests at most 10,000 files from 100 responses. `matching.py` keeps up to 30 candidates, preserving a strong source from a second peer when available. A strong match requires an exact title match, primary artist evidence, matching version tokens, and known duration within tolerance. [Search client](app/slskd.py) · [Ranker](app/matching.py)
- **Approval and transfer.** Individual searches go to review by default. Manual Find and Download receive priority while bulk work continues to receive slots. Manual downloads save the selected source and use the same scheduler as bulk approvals. Bulk confirmation approves the best strong source and up to one fallback per track, preferring a different peer for the fallback. Preserve the candidate and bulk confirmation revision checks. The scheduler sends up to two concurrent requests of up to five files each, grouped by peer. Within a priority group it favors peers below the optional slot target, then peers with no current downloads and peers advertising a free upload slot. Each file uses one transfer slot. [Queue service](app/service.py) · [Approval and scheduling queries](app/db.py)
- **Recovery and completion.** The bridge saves a batch UUID before sending and reconciles against slskd roughly every five seconds. Reuse that UUID for eligible retries. Hold ambiguous transfers with their submission identity, count any matching active daemon file against capacity, and reserve fallback for a confirmed failure. slskd owns transfer history in its named Docker volume. The completion hook writes an event to `data/slskd/post-download/pending`, the watcher renames the file, and the bridge links the final path from the handled event by transfer ID. Local scans are read-only and can repair links using file tags. [Completion hook](scripts/enqueue-download.sh) · [Renamer](scripts/rename_completed_downloads.py) · [Local scanner](app/library.py)

Keep both web interfaces bound to host loopback. The bridge mounts completed downloads read-only. slskd and the renamer write to the downloads folder. `LIBRARY_DIR` is read-only and is shared to Soulseek peers. Treat environment files, OAuth tokens, databases, logs, catalogs, and music as local data.

## Search and download tuning

### Preferences applied while the app runs

Save changes in **Preferences → Download preferences**. The API validates the values in `SettingsInput` and stores them in SQLite. Search time and matching rules are read when each search starts. Retry a track after a matching change to replace its saved candidates. Bulk preparation can reuse saved review results. [API settings](app/main.py) · [SQLite defaults](app/db.py) · [Browser controls](app/static/index.html)

| Preference | Default and range | What it controls |
| --- | --- | --- |
| Search time (`search_seconds`) | 15 s, 5–60 s | Time for peers to respond. Longer windows can find slower peers and increase the time each track occupies a search worker. |
| Parallel searches (`search_workers`) | 2, 1–2 | Simultaneous bridge search jobs. slskd 0.26.2 supports two concurrent searches. [Daemon limit](https://github.com/slskd/slskd/blob/0.26.2/src/slskd/Program.cs#L650-L658) |
| Fast first-pass search (`fast_search`) | Off | Uses a first pass of up to 7 seconds followed by one full title-only search if no strong candidate is available. A 5-second setting uses a single pass. |
| Preferred format (`quality`) | FLAC first, then MP3 (`flac_mp3`) | `mp3` allows only MP3. `any` allows any supported format and bypasses the MP3 bitrate floor. In FLAC-first mode, FLAC breaks ties after match strength and score. |
| Minimum MP3 bitrate (`min_bitrate`) | 320 kbps. UI options are 320, 256, 192, or any (0). | Applies in FLAC-first and MP3-only modes. A positive floor excludes MP3 files with unknown bitrate. |
| Duration tolerance (`duration_tolerance`) | 5 s, 1–30 s | Maximum difference when both durations are known. A result with missing duration can be reviewed and is ineligible for automatic approval. |
| Maximum queued / active transfers (`max_inflight`) | 40, 1–200 | Bridge cap for files in `submitting`, `queued`, or `downloading`. Approved files can wait in the bridge while slots are full. Search workers run independently of transfer capacity. |
| Preferred slots per peer (`peer_slot_target`) | 0, 0–200 | Zero disables the preference. A positive target favors approved peer groups below that count, including other active slskd files. The scheduler can exceed it to fill available slots. |
| Auto-download strong individual matches (`auto_download`) | Off | Approves eligible individual matches automatically. The confirmed fallback belongs to the bulk workflow, which requires its own approval. |

### Docker and daemon settings

Set the Compose variables in `.env`. These defaults are defined in [compose.yaml](compose.yaml) and [app/config.py](app/config.py).

| Variable | Default | What it controls |
| --- | --- | --- |
| `DOWNLOAD_SLOTS` | 20 | Passed to both the bridge and slskd. The bridge subtracts queued and active daemon transfers started outside the bridge, floors the remainder at zero, then takes the smaller of that result and `max_inflight`. Bridge files already in flight count against that limit. |
| `DOWNLOAD_SPEED_LIMIT` | 100000 KiB/s | Aggregate slskd download rate cap. It has no effect on a peer's upload rate or queue position. |
| `SOULSEEK_PORT` | TCP 50300 | Published host peer port. Compose maps it to TCP 50300 in the container. Check that the externally reachable port matches the one slskd advertises when changing the mapping. [slskd listen port](https://github.com/slskd/slskd/blob/0.26.2/docs/config.md#listen-ip-address-and-port) |
| `DOWNLOADS_DIR` / `INCOMPLETE_DIR` | `./downloads` / `./incomplete` | Completed and partial files. Keep the incomplete directory and `slskd-data` volume across restarts to preserve partials and transfer history. |

For example, with 20 slots and 6 downloads started directly in slskd, a bridge preference of 8 allows up to 8 in-flight bridge files. A preference of 40 allows up to 14 in that situation. Lowering the preference leaves existing transfers running and delays subsequent submissions until capacity is available.

The daemon reads `data/slskd/slskd.yml`, seeded from [scripts/slskd.default.yml](scripts/slskd.default.yml) on initial setup. Use the YAML for slskd-specific settings such as `transfers.download.retry` (partial resume policy, attempts, and delays in milliseconds) and `soulseek.connection.timeout` (milliseconds, with a 30-second minimum for the transfer timeout). YAML values override daemon environment variables, so keep the daemon's slot count aligned with the bridge's `DOWNLOAD_SLOTS`. Compose sets the container music paths with command-line arguments. slskd watches YAML for changes and indicates when a reconnect or restart is required. [slskd configuration for 0.26.2](https://github.com/slskd/slskd/blob/0.26.2/docs/config.md)

Apply shared `.env` and mount changes with `make up` after draining transfers. Use `make refresh` for bridge-only changes. **Pause queue** pauses background dispatch. Existing searches and slskd transfers continue. Find, manual approvals, and batch confirmations can add work while paused. **Resume queue** starts dispatching it.

### Diagnose before tuning

Start from the defaults and change one setting at a time. Compare a small representative playlist using search completion time, tracks with strong matches, and the split between approved, remotely queued, and downloading files.

| Symptom | What to check or change |
| --- | --- |
| Searches stay pending | Check the queue status and the Soulseek login in the bridge or at `GET /api/slskd/status`. Both `isConnected` and `isLoggedIn` must be true before starting a search. Use `make logs SERVICE=slskd` for connection errors. |
| Searches run but peers return few files | Check peer connectivity and try increasing the search time from 15 to 25 seconds. Keep two workers when collection is healthy. Try one if search creation repeatedly hits a rate limit or another app is submitting searches to the same daemon. |
| Peers return files but few meet the filters | Check playlist title, artist, and duration first. For a test batch, change one quality or tolerance setting and retry. Review candidates manually when evaluating a wider duration window or lower bitrate. |
| Approved files wait in the bridge | Compare `max_inflight` with the remaining daemon slots and check **Download batches**, slskd transfers, and bridge logs. Remotely queued files also count. Increase the bridge cap only when it is the active limit. |
| Transfers wait at peers or run slowly | Check the peer queue, peer upload rate, and the daemon's aggregate speed cap. More slots can add concurrent files when capacity is available. Peer queue position and upload capacity depend on the peer. |
| A submission times out or history is missing | Use **Inspect transfer → Check transfer** for a held download. A slow enqueue can still complete, and reconciliation can recover late or resumed transfers using the saved identifiers. |

## Verification and releases

- Run `make test` with Python 3.11 or newer. `tests/test_bridge.py` covers search timing, ranking, and reconciliation. `tests/test_bulk_workflow.py` covers confirmation, scheduling, and slot accounting. Both use mocked Spotify or slskd services.
- Run `make config` after Compose changes. When checking setup from scratch, use a separate project and generated fixtures so the running queue and music are left intact.
- Before restarting slskd, pause the bridge queue and wait for active and remotely queued transfers to finish. Retain the `slskd-data` volume and incomplete downloads.
- Use a `vMAJOR.MINOR.PATCH` tag on the verified commit for GitHub releases. Include installation and upgrade notes that apply to the release. Confirm the GitHub release and tag point to the intended commit.
