# Playlist Bridge

A local browser app that imports Spotify playlist metadata or Exportify CSVs, searches Soulseek through **slskd**, and keeps one persistent track library across all playlists. It runs on your machine; no hosted service or subscription is required for the app itself.

Default quality: **FLAC first, then MP3 at 320 kbps or above**. Match review is enabled initially. In Preferences, enable automatic downloading of strong matches to process large playlists unattended. Download only music you are authorized to obtain, and share only files you have permission to share.

## Start with Docker Desktop

Run the Make commands from this folder. Use `make` to list the available shortcuts.

```sh
make setup
```

This creates a private `.env`, random slskd API and web passwords, persistent data folders, and your local user/group IDs. Existing settings are preserved. Edit `.env` to set:

```dotenv
SOULSEEK_USERNAME='your-soulseek-username'
SOULSEEK_PASSWORD='your-soulseek-password'
SPOTIFY_CLIENT_ID=your-spotify-client-id
```

Use single quotes around values containing spaces, `$`, or `#`. Spotify login uses Authorization Code with PKCE and requires only the Client ID from your developer dashboard.

Start Docker Desktop, then run:

```sh
make up
```

Open **[Playlist Bridge](http://127.0.0.1:8765)**. slskd’s own UI is at [http://127.0.0.1:5030](http://127.0.0.1:5030). Its login is `bridge`, with the random `SLSKD_WEB_PASSWORD` in `.env`. The app talks to slskd over Docker’s internal network.

Both web UIs bind to `127.0.0.1`. Only the Soulseek peer port, TCP 50300, is published for inbound peer connections. The app container listens on all interfaces inside Docker so the localhost mapping works; it is not published on your LAN.

If `.env` values change, recreate the containers:

```sh
make recreate
```

Stop everything with `make down`. Bind-mounted music and databases are preserved.

## Connect Spotify or use CSVs

In the [Spotify developer dashboard](https://developer.spotify.com/dashboard), add this exact redirect URI to your app:

```text
http://127.0.0.1:8765/api/spotify/callback
```

Click **Connect**, authorize in your browser, then paste a playlist URL or choose **Browse my playlists**. User login is required for private playlists and user-specific access; a Client ID and secret are application credentials, not a logged-in user token.

Spotify’s current development rules require Premium for the app owner, restrict authorized users, and can limit playlist contents to playlists the user owns or collaborates on. Endpoint changes for older integrations were postponed, so actual access depends on your app. The importer handles both `/items` with the `item` field and older `/tracks` responses. It paginates the full playlist and skips local tracks and episodes. See Spotify’s [migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide) and [developer access update](https://developer.spotify.com/blog/2026-02-06-update-on-developer-access-and-platform-security).

When a playlist is unavailable through your own app, export it with [Exportify](https://exportify.net/) and import the downloaded CSV. The importer supports the documented [Exportify columns](https://github.com/watsonbox/exportify#exported-data), including Spotify track URIs, artists, duration and ISRC, as well as plain `title,artist,album,duration_ms` CSVs. Drag in multiple files to import many playlists at once. Exportify’s ability to access a particular playlist depends on its current Spotify access; this app does not assume or borrow its credentials. ZIP exports should be extracted first.

CSV filenames identify playlists: reimporting the same filename refreshes its membership. Use distinct filenames for distinct playlists. Spotify playlist IDs identify direct imports. Imports only update metadata and membership; they do not start downloads. Removing a song from a refreshed playlist does not delete its library record or music file.

## Bulk workflow

1. Import your playlists.
2. If you already have music files, set `LIBRARY_DIR` below and click **Scan local music** before starting the queue.
3. Choose quality and matching preferences. Defaults: FLAC → 320 kbps MP3, five-second duration tolerance, two parallel searches, and at most 40 queued/active transfers.
4. Click **Find missing tracks** for all playlists or for the playlist selected in the sidebar.
5. Use **Review matches** to choose files. Enable **Download strong matches automatically** for unattended batches. Automatic matches require title, primary artist, version qualifiers and known duration. Missing duration, uncertain artist or version results stay in review.
6. Monitor progress. **Retry missing / failed** searches tracks that failed or had no match. Imported, queued, transferring, collected, and deliberately skipped tracks are not blindly submitted again.

To work with a smaller batch, check individual tracks or use the header checkbox to select the current page. **Select artists** lets you choose multiple artists and add all their tracks in the current library or playlist, including other pages and collaborations. Overlapping artists add each track once. Selections stay checked as you change pages, searches, filters, or playlists; **Clear selection** resets the batch.

Click **Find selected** to search only selected tracks that are new, missing, failed, or skipped. Once results are ready, click **Review selected**, choose one file for each track you want, and click **Download chosen files**. Tracks left on **Choose later** remain available for review. If a submission fails or the transfer queue fills up, the dialog keeps the remaining choices so you can try again. Automatic downloading still follows your Preferences.

**Pause queue** stops new searches and automatic submissions. Searches already running finish into review; slskd downloads already queued continue. Manual downloading from the review dialog is still available. Manage or cancel existing transfers in slskd’s UI.

Search results are metadata matches, not acoustic fingerprints. Duration, bitrate, names and formats can be wrong or missing on a peer’s files. Review is the initial default for this reason. Unknown MP3 bitrate is rejected when a minimum is specified. The FLAC preference does not verify that a file contains a genuine lossless recording.

## How repeated songs are avoided

All playlists refer to a shared SQLite track record, including its queue state and download history:

- Spotify track ID is the first identity.
- ISRC links the same recording across different releases or Spotify IDs.
- Exact normalized title and complete artist list, plus duration within two seconds, provide a conservative fallback. Conflicting known ISRCs are kept separate. Punctuation, case and accents are normalized; live/remix/version qualifiers are retained.
- A track is claimed atomically before search or submission. Two overlapping playlists cannot queue that record twice.
- A unique slskd batch ID is saved **before** submission. If an HTTP response is lost or the app restarts, reconciliation uses that same batch ID, preventing another batch from being created.
- Tagged local files are matched by ISRC or the same conservative metadata rule. Scanning is read-only and does not rename or retag files.

This deliberately favors avoiding incorrect merges. Missing IDs and missing duration may leave apparent duplicates distinct. Different recordings of the same song can have different ISRCs. Files downloaded outside this app are recognized only when you scan a configured folder and their tags match.

Keep `data/app/library.sqlite3` and `data/slskd` across restarts. If slskd history disappears, an unconfirmed transfer is held instead of downloading again; inspect the transfer in slskd. Collected records remain collected even if a music file is later removed. This first version has no force-redownload or acoustic-fingerprint deduplication feature.

## Music folders and concurrency

```dotenv
DOWNLOADS_DIR=./downloads
LIBRARY_DIR=/absolute/path/to/your/authorized/music
DOWNLOAD_SLOTS=20
DOWNLOAD_SPEED_LIMIT=100000
```

Docker mounts the download folder for slskd to write and for the app to read. `LIBRARY_DIR` is mounted read-only into both containers and is **shared to Soulseek peers**. The default is an empty `./shared` directory; downloads are not shared by default. Select that directory intentionally. For an existing external folder, make sure Docker Desktop is allowed to mount it, then recreate the containers and run the scan.

The app limits simultaneous searches to two and bounds the transfer queue. slskd independently allows 20 parallel download slots; actual concurrency depends on peers’ availability and upload queues. One slskd instance handles multiple transfers; additional containers are unnecessary. The download speed setting is in KiB/s. Downloads and partial files persist in separate host folders. Use a separate Soulseek account if another Soulseek client is already connected: concurrent logins to one account can disconnect each other. For better reachability, forward router TCP port 50300 to this machine, if your network permits it. slskd’s [Docker guide](https://github.com/slskd/slskd/blob/0.26.0/docs/docker.md) and [configuration guide](https://github.com/slskd/slskd/blob/0.26.0/docs/config.md) explain its settings. The integration and image are pinned to **slskd 0.26.0**, including its batch-download API.

## Run the app directly on macOS

If you prefer only slskd in Docker, complete `make setup` and edit `.env` as described above, then run:

```sh
make local
```

Do not also run the `bridge` container on the same port. The script creates a Python virtual environment and uses the same `.env`. For direct Python execution, set `MUSIC_DIRS=./downloads;/absolute/path/to/your/music` to scan external music; `LIBRARY_DIR` controls Docker mounts, while `MUSIC_DIRS` controls native scanning. Python 3.11 or newer is required. OAuth tokens are saved locally with mode 0600; app data folders use mode 0700. `.env`, databases and downloads are excluded from Git and the Docker build context.

## Troubleshooting and checks

```sh
make status
make logs SERVICE=slskd
make logs SERVICE=bridge
make config
make test
```

If slskd is online but not connected to Soulseek, check its network credentials and logs. If Spotify returns 403, check the dashboard’s authorized users, Premium and playlist ownership; CSV import remains available. A queue full of peer-waiting downloads can delay new searches; increase the queue bound in Preferences or manage those transfers in slskd. Automatic matching respects settings at search time; re-search a review result after changing quality to replace its candidates.

**Search activity without downloads:** automatic downloading is off initially. Open **Review matches** and choose **Download**, or enable **Download strong matches automatically** in Preferences before searching. Tracks already marked **Not found** require **Retry missing / failed**; **Find missing tracks** starts tracks that have not been searched yet. The slskd 0.26.0 search API interprets `searchTimeout` in milliseconds despite its documentation saying seconds ([upstream report](https://github.com/slskd/slskd/issues/1820)); the bridge converts the Preferences value from seconds to milliseconds.

The tests cover CSV and Spotify schemas, overlap and version handling, quality ranking, local-library lookup, completed-versus-failed transfers, persistent queue recovery, and lost HTTP responses using mocked remote services. Real Spotify login and a Soulseek file transfer require your accounts and are not validated by these tests.

## Alternatives explored

| Tool | Fit |
| --- | --- |
| [Sockseek](https://github.com/fiso64/sockseek), formerly slsk-batchdl / sldl | Closest ready-made alternative: direct Spotify/CSV input, ranking, and local library skipping; useful if a command line workflow is sufficient. It connects to Soulseek itself. |
| [slskd](https://github.com/slskd/slskd) | The transfer daemon used here: browser UI, API, persistent downloads and Docker support. Playlist import and cross-playlist identity are handled by this app. |
| [Soularr](https://github.com/mrusse/soularr) with Lidarr | Connects Lidarr’s wanted albums to slskd; fits an album-focused library and adds a larger stack than this playlist-focused app needs. |
| [Exportify](https://exportify.net/) | Metadata export fallback, then CSV import here. It does not provide audio downloads. |

Sockseek is the simplest alternative to maintaining this app. This app adds a local browser workflow around your requested slskd backend and a single database for overlapping playlists.
