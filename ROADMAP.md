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

## Next performance experiments

### Test a fast search followed by a deeper pass

Two workers using full 15-second windows can search about eight tracks per minute, or 12½ minutes for 100 tracks before overhead. The pinned daemon supports two concurrent searches and saves peer candidate details at finalization. Compare the current search with a completed 5–8 second first pass, then try one longer search with an alternate query for unresolved tracks. Preserve a strong result from a different peer before limiting the list to 30. A generated case with 30 strong FLAC results from one peer crowded out the only independent fallback. [Bridge search](app/slskd.py) · [Matching](app/matching.py) · [slskd search limit](https://github.com/slskd/slskd/blob/0.26.2/src/slskd/Program.cs#L650-L658) · [slskd finalization](https://github.com/slskd/slskd/blob/0.26.2/src/slskd/Search/SearchService.cs#L264-L331)

### Spread download capacity across peers

Add time in stage, throughput, queue position when reported, and a breakdown of bridge versus external slskd slot usage. Use those measurements to test a soft per-peer limit across approved sources at the same total capacity. Compare approval-to-first-byte and verified files per minute. Measure transfer reconciliation payload and duration with a large daemon history before changing its polling strategy. [Peer selection](app/db.py) · [Transfer reconciliation](app/service.py)

## Workflow improvements

- **Explain matches and misses.** Show duration difference, version evidence, format, and peer availability. Explain why results failed and offer an editable search query. Flag missing durations during import because they prevent automatic strong approval. Revalidate saved candidates when matching preferences change. [Matching](app/matching.py) · [Bulk preparation](app/db.py)
- **Make collection status reflect the file.** Distinguish finalizing, verified, missing, and unavailable-drive states. Offer **Find replacement** after a file goes missing. Index completed files as they arrive, add a local ISRC index, and run incremental scans in the background. A generated import against 30,000 indexed-file fixtures took 0.89 seconds with the current schema and 0.02 seconds with an ISRC index. [Local scan](app/library.py) · [Local lookup](app/db.py)
- **Carry playlists through to playback.** Show imported source order, export verified files as M3U8 and missing tracks as CSV, and show additions and removals on reimport. Use Spotify playlist snapshot IDs to skip fetching unchanged playlists. [Playlist storage and listings](app/db.py) · [Spotify snapshot guidance](https://developer.spotify.com/documentation/web-api/concepts/rate-limits#use-the-snapshot_id)
- **Keep large libraries responsive.** Replace repeated full track-page reads with lightweight change checks and fetch detailed data when it changes. On a generated 25,000-track library, the genre-filtered read took about 130 ms versus 19 ms unfiltered before HTTP or rendering. Support accent-insensitive terms across artist, title, and album in one query. [Browser polling](app/static/app.js) · [Library queries](app/db.py)

## Benchmark

Use the same representative mix of common recordings, rare edits, and imports with incomplete metadata to compare search and scheduling changes. Record time to first strong match, strong-match coverage, wrong-version rate, independent fallback coverage, approval-to-first-byte, and verified files per minute. Report medians and slow cases, including time lost to peer queues. The initial review passed 57 mocked tests. The timing figures above come from generated local fixtures, and live Soulseek throughput remains to be measured.
