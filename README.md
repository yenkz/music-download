# Playlist Bridge

A local browser app that imports Spotify playlist metadata or Exportify CSVs, searches Soulseek through **slskd**, and keeps one persistent track library across all playlists. It runs on your machine; no hosted service or subscription is required for the app itself.

The default quality is **FLAC first, then MP3 at 320 kbps or above**. Bulk downloads use one confirmation for the best matches and fallbacks. Download only music you are authorized to obtain, and share only files you have permission to share.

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

Compose starts the bundled download renamer automatically. New downloads are named from their audio tags as they complete, and the final filename appears in the track’s **Details**.

Both web UIs bind to `127.0.0.1`. Only the Soulseek peer port, TCP 50300, is published for inbound peer connections. The app container listens on all interfaces inside Docker so the localhost mapping works; it is not published on your LAN.

If `.env` values change, recreate the containers:

```sh
make recreate
```

Stop everything with `make down`. Music and application data persist across container restarts and replacements.

## Connect Spotify or use CSVs

In the [Spotify developer dashboard](https://developer.spotify.com/dashboard), add this exact redirect URI to your app:

```text
http://127.0.0.1:8765/api/spotify/callback
```

Click **Connect**, authorize in your browser, then paste a playlist URL or choose **Browse my playlists**. User login is required for private playlists and user-specific access; a Client ID and secret are application credentials, not a logged-in user token.

Choose **Import Liked Songs** to import your saved library. If Spotify needs permission to read your saved songs, the import starts after you grant it. The import follows every page and refreshes the same Liked Songs entry when repeated. You can open the playlist as soon as the tracks are saved, while the app looks up available artist genres and tempo in the background. [Spotify saved tracks](https://developer.spotify.com/documentation/web-api/reference/get-users-saved-tracks) · [Spotify audio features access](https://developer.spotify.com/blog/2024-11-27-changes-to-the-web-api)

Spotify’s current development rules require Premium for the app owner, restrict authorized users, and can limit playlist contents to playlists the user owns or collaborates on. Endpoint changes for older integrations were postponed, so actual access depends on your app. The importer handles both `/items` with the `item` field and older `/tracks` responses. It paginates the full playlist and skips local tracks and episodes. See Spotify’s [migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide) and [developer access update](https://developer.spotify.com/blog/2026-02-06-update-on-developer-access-and-platform-security).

When Liked Songs or another playlist is unavailable through your own app, you can import its CSV. Exportify can include artist and album genres and tempo when available. The importer also accepts plain CSVs with `title,artist,album,duration_ms` and optional `year`, `genre`, `style` and `bpm` columns. Importing a CSV with matching track IDs adds its metadata to existing tracks. Drag in multiple files to import many playlists at once. Extract ZIP exports first. [Exportify](https://exportify.app/) · [Exportify columns](https://github.com/watsonbox/exportify#export-format)

CSV filenames identify playlists: reimporting the same filename refreshes its membership. Use distinct filenames for distinct playlists. Spotify playlist IDs identify direct imports. Imports only update metadata and membership; they do not start downloads. Removing a song from a refreshed playlist does not delete its library record or music file.

### Automatic genre lookup

Spotify, Liked Songs, and CSV imports queue a background lookup as soon as the playlist is saved. The sidebar shows progress and the filters read new genres and BPM as they are saved. The app resumes unfinished jobs after a restart.

The local catalog matches Beatport by ISRC, title, and duration, and applies verified Bandcamp CSV tags by Spotify ID or ISRC. It fills remaining genre gaps with Discogs release matches and MusicBrainz artist tags. Build or refresh the catalog with the snapshots you want available:

```sh
.venv/bin/python -m app.genre_catalog \
  --beatport snapshots/bp_track.csv snapshots/bp_genre.csv snapshots/bp_subgenre.csv \
  --discogs snapshots/discogs_masters.xml.gz \
  --musicbrainz snapshots/artist_genres_extract.jsonl.gz snapshots/musicbrainz_genres.json \
  --bandcamp-csv data/liked-songs-bandcamp-styles.csv
```

The command replaces `data/app/genre-catalog.sqlite3` atomically, so include all the sources you want to keep. Beatport's track file can also be the ZIP containing `bp_track.csv`. Get the inputs from the [Beatport snapshot](https://www.kaggle.com/datasets/mcfurland/10-m-beatport-tracks-spotify-audio-features), [Discogs monthly dumps](https://data.discogs.com/), and [Soundlore MusicBrainz extract](https://github.com/aydearcas/Soundlore/tree/main/sources). Pass `--bandcamp-csv` once for each verified metadata CSV. [Bandcamp’s documented API](https://bandcamp.com/developer) covers label and fulfillment accounts.

Optional live lookups use recording IDs for tracks still missing genres. Set `APPLE_MUSIC_DEVELOPER_TOKEN` and optionally `APPLE_MUSIC_STOREFRONT` (defaults to `us`) for [Apple Music](https://developer.apple.com/documentation/applemusicapi/get-multiple-catalog-songs-by-isrc). Set `GENRE_LOOKUP_DEEZER=true` to enable Deezer album genres. Both are off by default. Restart the bridge after changing these settings.

## Bulk workflow

1. Select **Liked Songs** or another playlist in the sidebar. If you already have music files, set `LIBRARY_DIR` below and click **Scan local music**.
2. Expand **Filters** beside search. Pick artists from the results, include or exclude genres and styles, and set inclusive release-year and BPM ranges. Click **Apply filters** to update the library. Rock also matches tags such as indie rock. A BPM range keeps tracks with unknown BPM by default. When you only exclude genres, the default keeps untagged tracks and shows how many are missing tags. **Add metadata CSV** fills available tags for tracks with matching Spotify IDs or ISRCs in the current playlist.
3. Use **Prepare** to search eligible tracks across every page of the filtered view. Check individual tracks to narrow the batch further. Changing the playlist, search, or filters clears the selection. The button shows the eligible count.
4. Approve once. While the batch is searching, **Confirm as matches are found** authorizes each track’s best strong match and one fallback as the results come in. You can also wait for all searches to finish and review the exact sources before confirming. The default format preference is FLAC followed by 320 kbps MP3.
5. Open **Download batches** to monitor progress. A fallback is tried once after a confirmed failure. **Needs attention** lists missing fallbacks, uncertain matches, failed searches and transfer errors. You can review uncertain matches individually.

**Pause queue** stops new searches and transfer submissions. Searches already running finish and existing slskd transfers continue.

Search results are metadata matches, not acoustic fingerprints. Duration, bitrate, names and formats can be wrong or missing on a peer’s files. Review is the initial default for this reason. Unknown MP3 bitrate is rejected when a minimum is specified. The FLAC preference does not verify that a file contains a genuine lossless recording.

## How repeated songs are avoided

All playlists refer to a shared SQLite track record, including its queue state and download history:

- Spotify track ID is the first identity.
- ISRC links the same recording across different releases or Spotify IDs.
- Exact normalized title and complete artist list, plus duration within two seconds, provide a conservative fallback. Conflicting known ISRCs are kept separate. Punctuation, case and accents are normalized; live/remix/version qualifiers are retained.
- A track is claimed atomically before search or submission. Two overlapping playlists cannot queue that record twice.
- A unique slskd batch ID is saved **before** submission. If an HTTP response is lost or the app restarts, reconciliation uses that same batch ID, preventing another batch from being created.
- Tagged local files are matched by ISRC or the same conservative metadata rule. Scanning is read-only and does not rename or retag files.

The bridge uses the slskd transfer ID to link each completed download to its final filename. Use **Scan local music** to recover links for older downloads or files moved or renamed outside the hook when their tags match.

This deliberately favors avoiding incorrect merges. Missing IDs and missing duration may leave apparent duplicates distinct. Different recordings of the same song can have different ISRCs. Files downloaded outside this app are recognized only when you scan a configured folder and their tags match.

Back up `data/app/library.sqlite3`, `data/slskd` and the Compose `slskd-data` volume. The volume keeps slskd's live SQLite databases inside Docker's Linux VM. On the first `make up` after updating, slskd copies its existing databases from `data/slskd/data` into the volume at startup, keeping the original files as a migration snapshot. If slskd history disappears, an unconfirmed transfer is held instead of downloading again; inspect the transfer in slskd. Collected records remain collected even if a music file is later removed. This first version has no force-redownload or acoustic-fingerprint deduplication feature.

## Music folders and concurrency

```dotenv
DOWNLOADS_DIR=./downloads
INCOMPLETE_DIR=./incomplete
LIBRARY_DIR=/absolute/path/to/your/authorized/music
DOWNLOAD_SLOTS=20
DOWNLOAD_SPEED_LIMIT=100000
```

Docker gives slskd write access to `DOWNLOADS_DIR` and `INCOMPLETE_DIR`. The bridge mounts `DOWNLOADS_DIR` read-only. `LIBRARY_DIR` defaults to `./shared`, is mounted read-only into both containers, and is **shared to Soulseek peers**. Docker Desktop needs access to all three existing folders before you recreate the containers and run the scan.

New setups save completed downloads directly in `DOWNLOADS_DIR`. To use this layout with an existing `data/slskd/slskd.yml`, set `transfers.download.destination.subdirectory` to the quoted string `'{}'`. With `transfers.download.destination.exists` set to `rename`, slskd gives incoming files a unique name when their filename is already in use.

### Automatic download names

The `download-renamer` service bundles the filename rules from `flatten-music` (formerly `fm`). It renames completed files in place to `Artist - Track (Version).ext` using embedded tags. The version is included when available, and a collision adds a suffix such as `[2]`. Files without usable artist or title tags keep their original names. Both `make up` and `make local` start the service. [Bundled filename rules source](https://github.com/yenkz/music-scripts/blob/4067aefedfb5b66058ab9cf6148fb7295bf90298/flatten_music/flatten_music.py)

For an existing checkout, check `data/slskd/slskd.yml` for `integrations.scripts.rename_completed_download`. If it’s missing, merge the entry into your existing YAML. [Default slskd configuration](scripts/slskd.default.yml)

If you installed the old macOS LaunchAgent, let it finish any pending renames, then unload it before starting the Compose service.

```sh
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.music-download.rename-completed.plist"
```

Move the unloaded plist out of `~/Library/LaunchAgents` so it stays disabled after login. Run `make up` to apply the Compose changes once slskd has finished any active transfers. Check renames with `make logs SERVICE=download-renamer`. The completion hook follows the [slskd script configuration](https://github.com/slskd/slskd/blob/0.26.2/docs/config.md#scripts).

slskd 0.26.2 supports two simultaneous searches. The bridge starts the next search as soon as a search worker is free, even while downloads are waiting for slots. Shorter search times in Preferences can finish batches sooner and may miss slower peers. The default is 15 seconds. [slskd source](https://github.com/slskd/slskd/blob/0.26.2/src/slskd/Program.cs#L657)

The bridge groups approved files from the same peer into requests of up to five files and can submit to two peers concurrently. It prioritizes peers with no current downloads, using advertised free upload slots to break ties. Each file still uses one transfer slot. The limit in Download preferences works within `DOWNLOAD_SLOTS`, which defaults to 20 and also counts downloads started directly in slskd. When automatic downloads are enabled, strong individual matches can wait as approved downloads until a slot opens. Actual transfer speed depends on peers’ availability and upload queues. The download speed setting is in KiB/s. Downloads and partial files persist in separate host folders. Use a separate Soulseek account if another Soulseek client is already connected, since concurrent logins to one account can disconnect each other. For better reachability, forward router TCP port 50300 to this machine, if your network permits it. Compose pins the daemon to **slskd 0.26.2**. [slskd Docker guide](https://github.com/slskd/slskd/blob/0.26.2/docs/docker.md) · [slskd configuration guide](https://github.com/slskd/slskd/blob/0.26.2/docs/config.md)

## Run the app directly on macOS

To run the bridge itself outside Docker, complete `make setup` and edit `.env` as described above, then run:

```sh
make local
```

Do not also run the `bridge` container on the same port. The script creates a Python virtual environment and uses the same `.env`. Native scans use `DOWNLOADS_DIR` by default. To include external music, set `MUSIC_DIRS` to a semicolon-separated list containing the downloads and library folders. `LIBRARY_DIR` controls Docker mounts. Python 3.11 or newer is required. OAuth tokens are saved locally with mode 0600; app data folders use mode 0700. `.env`, databases and downloads are excluded from Git and the Docker build context.

## Troubleshooting and checks

```sh
make status
make logs SERVICE=slskd
make logs SERVICE=bridge
make config
make test
```

Queued searches wait for slskd to connect and log in to Soulseek. If it stays offline, check the network credentials and logs. If Spotify returns 403, check the dashboard’s authorized users, Premium and playlist ownership; CSV import remains available. A full transfer queue can delay approved downloads. Bulk searches can continue while transfers wait. Automatic matching respects settings at search time; re-search a review result after changing quality to replace its candidates.

Open **Download batches** to check search and transfer progress. Individual searches use **Review matches** unless you enable individual automatic downloads in Preferences. The bridge converts its search time to milliseconds for slskd 0.26. [slskd timeout report](https://github.com/slskd/slskd/issues/1820)

The tests cover CSV and Spotify schemas, Liked Songs pagination, metadata filters, quality ranking, local-library lookup, and queue recovery. The bulk tests verify that searches wait for confirmation and a fallback waits for a terminal failure. Tests use mocked Spotify and Soulseek services.

## Alternatives explored

| Tool | Fit |
| --- | --- |
| [Sockseek](https://github.com/fiso64/sockseek), formerly slsk-batchdl / sldl | Closest ready-made alternative: direct Spotify/CSV input, ranking, and local library skipping; useful if a command line workflow is sufficient. It connects to Soulseek itself. |
| [slskd](https://github.com/slskd/slskd) | The transfer daemon used here: browser UI, API, persistent downloads and Docker support. Playlist import and cross-playlist identity are handled by this app. |
| [Soularr](https://github.com/mrusse/soularr) with Lidarr | Connects Lidarr’s wanted albums to slskd; fits an album-focused library and adds a larger stack than this playlist-focused app needs. |
| [Exportify](https://exportify.app/) | Metadata export fallback, then CSV import here. |

Sockseek is the simplest alternative to maintaining this app. This app adds a local browser workflow around your requested slskd backend and a single database for overlapping playlists.
