# Changelog

Playlist Bridge changes since the initial commit on 2026-11-30. Commit IDs identify where each change entered the project.

## v0.2.0 · 2026-12-01

### Functional features

- **Playlist downloads without review.** Added a one-click action for a playlist’s filtered view or selected tracks. It queues strong matches as they become available, keeps uncertain matches in review, and exposes progress in **Download batches**. The **Prepare** workflow remains available for reviewing sources before approval. (`1b5cf4b`)
- **Priority Find and Download.** Individual searches and approved sources receive priority while bulk work continues to receive slots. Manual downloads save the chosen source immediately for background submission. Find and Download can add work while dispatch is paused. (`267d59a`)
- **Transfer inspection and progress.** Added counts for pending searches, approvals, submissions, remote queues, active downloads, and holds. **Inspect transfer** shows the original source and identifiers and lets users check its daemon status. Track details show stage time, average speed, peer queue position when available, and time from approval to the first observed byte. (`267d59a`, `b3758d6`)
- **Optional fast search.** Added a first pass of up to seven seconds with a full-window, title-only retry when no strong match is found. Both passes use the same recording checks, and the shortlist preserves a strong source from a second peer when available. The feature defaults to off. (`b3758d6`)
- **Preferred slots per peer.** Added an optional target that favors peers below it within each priority group, counting both bridge and other slskd transfers. The scheduler can exceed the target to use spare capacity. The default of zero disables the preference. (`b3758d6`)
- **Search explanations and editable queries.** Review shows duration difference, title and version evidence, format, peer availability, and why files were filtered. Users can edit and rerun a query with the same matching checks. Imports also flag tracks missing the duration required for strong matching. (`5cfcf49`)
- **Verified collection and replacement searches.** The library distinguishes finalizing downloads, verified files, missing files, and unavailable drives. Startup and periodic scans can relink moved files, and **Find replacement** starts a priority search for a missing recording. (`5cfcf49`)
- **Multi-term library search.** Search accepts terms across artist, title, and album in any order and ignores accents and capitalization. Batch preparation uses the same search criteria as the library table. (`de11718`)

### Bug fixes and reliability

- **Safe recovery of uncertain transfers.** Retained the original batch ID and source after ambiguous submissions, conflicts, and interruptions. Reconciliation can adopt a matching existing transfer, count it once, free capacity for unresolved holds with no active file, and reuse the original ID for eligible retries. Fallbacks require a confirmed failure. (`267d59a`)
- **Current results required for approval.** Individual review checks the saved search revision before accepting a source. Changes to matching preferences or newly imported durations recheck saved choices, and draft batch confirmations validate the refreshed sources. (`267d59a`, `5cfcf49`)

### Non-functional changes

- **Faster local scans and imports.** Background scans reuse tags for unchanged files, completed downloads are indexed as they are linked, and an ISRC index speeds up local file matching during imports. (`5cfcf49`)
- **Responsive large libraries.** Status polling checks a library revision and refreshes the current track page only when the library changes. Compact page queries, cached normalization, and shared counts reduce database work. The project’s 25,000-track fixture recorded a drop from about 130 ms to 25 ms for a median genre-filtered page read. (`de11718`)
- **Test isolation and regression coverage.** `make test` uses a temporary application data directory. Added mocked tests for held transfers, priority scheduling, fast search, per-peer limits, match explanations, collection status, library refreshes, and direct batch approval. (`267d59a`, `b3758d6`, `5cfcf49`, `de11718`, `1b5cf4b`)
- **Maintenance notes and benchmarks.** Expanded `AGENTS.md` with architecture, tuning, and verification guidance. Added a project roadmap documenting transfer recovery, search and scheduling experiments, and measurements from generated fixtures. (`c596df8`, `267d59a`, `b3758d6`, `5cfcf49`, `de11718`)
- **Release documentation.** Added this changelog, removed the roadmap, and updated the README’s installation instructions to use v0.2.0.

## v0.1.0 · 2026-12-01

### Functional features

- **First working Playlist Bridge.** Introduced a local browser app for browsing or importing Spotify playlists through PKCE and importing multiple Exportify or plain CSV files. Playlists share a persistent SQLite library, using Spotify ID, ISRC, or normalized title and full artist list with a close duration to recognize the same recording. Tagged local files can be matched through a read-only scan. (`7aa37b4`)
- **Initial Soulseek workflow.** Added slskd-backed searches, candidate ranking, manual review, retry and skip controls, queue pause and resume, and optional automatic downloads for strong matches. The initial workflow supported track and artist selections, defaulted to FLAC followed by 320 kbps MP3, and persisted transfer IDs and queue state for recovery. (`7aa37b4`)
- **Spotify Liked Songs and metadata import.** Added a paginated, refreshable Liked Songs import with progress and background Spotify genre and tempo lookups. CSV imports gained year, genre, style, and BPM support, and a playlist-scoped metadata CSV can enrich existing tracks by Spotify ID or ISRC. (`4b93bfa`)
- **Library filters and navigation.** Added a sidebar and import status, artist and include/exclude genre filters, release-year and BPM ranges, and controls for missing metadata. Follow-up changes added title, album, status, and duration filters, clickable column filters, and a choice of 50 to 200 tracks per page. (`4b93bfa`, `e9eb853`)
- **Prepared download batches.** Reworked bulk downloads around a saved batch scoped to the filtered library or selected tracks across pages. Users can review and confirm sources after preparation or approve strong matches as they arrive. A confirmed failure can trigger one fallback, preferably from another peer. The batch view shows progress and items needing attention. (`4b93bfa`)
- **Automatic genre and tempo enrichment.** Imports enqueue background metadata jobs that resume after restart and report progress in the sidebar. Added a local catalog builder for Beatport, Discogs, MusicBrainz, and verified Bandcamp CSVs, with optional Apple Music and Deezer recording-ID lookups. (`e9eb853`)
- **Automatic download renaming.** New setups use a flat download folder with collision handling. The initial macOS renamer gained completion-event tracking so the bridge could link the exact final filename by transfer ID. It was then bundled as a network-disabled Docker watcher that renames files from audio tags, preserves files with insufficient tags, and records the final path. (`4b93bfa`, `71aea34`, `7f1f7e1`)

### Bug fixes and reliability

- **Transfer slot accounting and late recovery.** Counted downloads started directly in slskd against the shared slot limit, including files waiting in remote queues. Reconciliation recovers a transfer that appears after an enqueue timeout and reads current queue settings before replaying an eligible submission. (`e9eb853`, `b3774d0`)
- **Search and enqueue result handling.** Excluded locked, empty, duplicate, and unsupported peer files from ranking. Tracked slskd batch results by file so a failure in one file could be handled independently. Searches wait for a live Soulseek login and finalized responses, and an unavailable daemon returns interrupted searches to the queue. (`a6db1a7`, `90649e7`)
- **Restart recovery and file relinking.** Moved slskd’s live SQLite databases to a named Docker volume and migrated existing history while preserving the original files. The bridge recognizes transfers that slskd resumes with a new ID, displays the final filename, and can relink existing downloads through a tag scan. Native scans default to `DOWNLOADS_DIR`. (`90649e7`, `71aea34`)

### Non-functional changes

- **Local operation and maintenance commands.** Initial setup provisioned private credentials, persistent data directories, loopback-only web interfaces, a Docker stack, and a native Python option. A brief change removed most Make targets before they were restored with `make refresh` for bridge-only rebuilds. Later changes clarified update commands, validated music mounts, and made native mode start the Docker renamer. (`7aa37b4`, `4a705ce`, `4b93bfa`, `8e11996`, `7f1f7e1`)
- **Queue throughput and daemon upgrade.** Updated slskd from 0.26.0 to 0.26.2. Search workers run independently of transfer capacity, queue actions wake the worker promptly, and the scheduler groups up to five files per peer into each of two concurrent requests while favoring peers with available upload capacity. (`a6db1a7`)
- **Release documentation and tests.** Published setup, import, troubleshooting, backup, and upgrade guidance, and added a maintainer guide. Mocked tests cover import, matching, queue recovery, and scheduling, with dedicated coverage for bulk approvals, genre enrichment, and the renamer. (`7aa37b4`, `4b93bfa`, `e9eb853`, `b3774d0`, `a6db1a7`, `90649e7`, `71aea34`, `7f1f7e1`, `749256e`)
