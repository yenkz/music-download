# Playlist Bridge maintenance

## Project map

- `app/main.py` serves the FastAPI API and the browser UI in `app/static/`.
- `app/importers.py`, `app/spotify.py`, and `app/liked_import.py` handle playlist metadata. `app/genre_enrichment.py` and `app/genre_catalog.py` handle background metadata and the offline catalog.
- `app/db.py` owns SQLite track identity, playlist membership, queue state, and migrations. `app/service.py` coordinates searches and transfers, `app/matching.py` ranks files, and `app/slskd.py` wraps the daemon API.
- `app/library.py` scans tagged local music. `scripts/enqueue-download.sh` records completions for `scripts/rename_completed_downloads.py`, which uses the filename rules in `scripts/flatten_music_rules.py`.
- `Makefile`, `compose.yaml`, and `scripts/setup.py` are the normal setup and run entry points. Keep the user-facing instructions in `README.md` in sync with them and with the UI.

## Working on the queue and library

- Preserve cross-playlist track identity and existing SQLite data when changing imports or migrations. Known conflicting ISRCs stay separate. The metadata fallback requires the same normalized title and artist list and a duration within two seconds.
- Preserve atomic claims and persist the slskd batch ID before submission. Reuse it for retries and reconciliation. Hold transfers whose history is unavailable so they can be inspected before resubmission.
- Keep bulk confirmation tied to its source revision and limit each track to one approved fallback after a terminal failure. A full transfer queue should still allow review searches. slskd 0.26.2 supports two concurrent searches and expects search timeouts in milliseconds.
- Preserve transfer IDs in rename completion records so the bridge can link the final filename. Local scans are read-only and can repair links based on file tags.
- Keep both web interfaces bound to loopback in host mappings. Treat `.env`, OAuth tokens, databases, logs, catalogs, and music as local data. Use generated fixtures for tests.

## Verification and releases

- Run `make test` with Python 3.11 or newer. It creates a local virtual environment as needed. The test suite uses mocked Spotify and slskd services.
- Run `make config` for Compose changes. When checking setup from scratch, use a separate project and test data so the running queue and music are left intact.
- Use `make refresh` to rebuild only the bridge in an existing stack. Before restarting slskd, pause the bridge queue and wait for active and remotely queued transfers. Retain the `slskd-data` volume and incomplete downloads.
- Use a `vMAJOR.MINOR.PATCH` tag on the verified commit for GitHub releases. Include installation and upgrade notes that apply to that release. Confirm the GitHub release and tag point to the intended commit.
