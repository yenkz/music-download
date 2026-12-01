# Playlist Bridge roadmap

Optimize for **correct recordings collected per minute** and **time to the first useful result**. Keep exact recording and version checks, shared track identity across playlists, and transfer recovery across restarts.

## Implemented

### Recover ambiguous transfers and show what is blocking them

The review reproduced a one-slot stall when slskd reported that a file was already transferring and the bridge kept counting its unconfirmed submission. It also found that **Retry** could discard the batch ID needed to recover a timed-out transfer. [Reconciliation](app/service.py) · [Retry route](app/main.py)

- The bridge holds uncertain transfers with their original batch ID and selected source. It can adopt an existing transfer when the identity is established and count that transfer once.
- Unmatched holds free capacity after reconciliation. An eligible replay uses the same batch ID, and an approved fallback requires a confirmed failure.
- The queue shows searches waiting to start, approvals, submissions, slskd queue entries, active downloads, and holds. **Inspect transfer** opens the reason, source, identifiers, and a safe recheck.

### Prioritize individual Find and Download

The review found that an individual **Find** could join the end of a large bulk queue, while **Download** from review needed an immediate slot and waited for slskd. [Search claims](app/db.py) · [Manual approval](app/service.py)

- Manual searches and download approvals get priority while bulk work continues to receive slots. An approval saves the selected file immediately and the background scheduler submits it when capacity opens.
- Find and Download can add work while the queue is paused. **Resume queue** starts dispatching it.
- Individual approval validates the saved search revision before accepting the selected file. A stale review prompts the user to reopen the current results.

### Fast search followed by a deeper pass

- **Fast first-pass search** is off by default. When enabled, it uses a finalized search of up to 7 seconds, then one full-window title-only search if the first pass has no strong match. Both passes use the same recording checks.
- The 30-result shortlist preserves a strong source from a second peer when one is available. The first-pass experiment can miss fallbacks that would have arrived later. [Queue service](app/service.py) · [Matching](app/matching.py) · [slskd finalization](https://github.com/slskd/slskd/blob/0.26.2/src/slskd/Search/SearchService.cs#L264-L331)

### Spread download capacity across peers

- The queue shows bridge and other slskd slot usage. Track details show time in stage, average speed, peer queue position when reported, and elapsed time from approval to the first observed byte.
- **Preferred slots per peer** is off by default. A positive target spreads approved files across peers within each priority group while allowing a busy peer to use remaining capacity. The scheduler uses the approved sources and existing global slot limits. [Peer selection](app/db.py) · [Transfer reconciliation](app/service.py) · [slskd transfer reporting](https://github.com/slskd/slskd/blob/0.26.2/src/slskd/Transfers/Downloads/DownloadService.cs)

### Explain matches and misses

- Review shows duration difference, title and version evidence, format, and peer availability. Search misses report why files were filtered and let you edit the query.
- Imports flag tracks without durations. Matching preference changes recheck saved individual choices and draft batch sources before approval. [Matching](app/matching.py) · [Bulk preparation](app/db.py)

### Make collection status reflect the file

- Collection tracks distinguish finalizing, verified, missing, and unavailable files. **Find replacement** is available when the file is missing. Background scans reuse unchanged tags and can relink moved files.
- The bridge indexes tags when it links completed downloads and uses an ISRC index for local lookup. A generated import against 30,000 file fixtures took 0.89 seconds before adding the index and 0.02 seconds with it. [Local scan](app/library.py) · [Local lookup](app/db.py)

### Keep large libraries responsive

- The browser checks a library revision in its regular status poll and fetches the track page when that revision changes. Paging, searching, and changing filters load the requested view on demand. [Browser polling](app/static/app.js) · [Library queries](app/db.py)
- Library search combines accent-insensitive terms across artist, title, and album. The track table and bulk preparation use the same search.
- On a generated 25,000-track library, the median genre-filtered database read for a 200-row page dropped from about 130 ms to 25 ms. Idle polls skip that read.

## Workflow improvements

- **Carry playlists through to playback.** Show imported source order, export verified files as M3U8 and missing tracks as CSV, and show additions and removals on reimport. Use Spotify playlist snapshot IDs to skip fetching unchanged playlists. [Playlist storage and listings](app/db.py) · [Spotify snapshot guidance](https://developer.spotify.com/documentation/web-api/concepts/rate-limits#use-the-snapshot_id)

## Benchmark

Generated fixtures exercised the bridge worker, scheduler, and completion linker. Search windows and peer transfer times were simulated.

| Search result on 100 tracks | 15-second baseline | Fast first pass |
| --- | ---: | ---: |
| First strong match | 15 s | 7 s |
| All searches finished with two workers | 750 s | 650 s |
| Median / 90th percentile search time for strong matches, measured from dispatch | 15 / 15 s | 7 / 22 s |
| Tracks with a strong match | 80 | 80 |
| Tracks with an independent strong fallback | 80 | 50 |
| Wrong versions among strong matches | 0 | 0 |

The fixture contained 60 common recordings, 20 rare live versions, 10 tracks with missing durations, and 10 with only a wrong-version result. Thirty common recordings had a second source that arrived after the first pass.

| Transfer result on 14 approved files and four total slots | Peer target off | Two slots per peer |
| --- | ---: | ---: |
| Median / 90th percentile approval to first observed byte | 82.5 / 200 s | 40 / 200 s |
| Verified files in the first minute | 2 | 7 |
| Verified files over the full run | 3.43/min | 3.43/min |

Three peers served one file each at a time, with eight approvals going to the slowest peer. Both runs took 245 seconds, and the slowest file waited 215 seconds for its first byte. Verification used size-checked completion events and temporary files.

In 12 reconciliation passes against a mocked slskd download listing, 1,000 history rows produced a 0.56 MB response and took 3.7 ms median (4.9 ms maximum). At 25,000 rows, the response was 13.4 MB and reconciliation took 62.9 ms median (84.2 ms maximum). The measurement covered local JSON decoding and bridge reconciliation. The working poll interval remains about five seconds. Live Soulseek timing and daemon response latency remain to be measured.
