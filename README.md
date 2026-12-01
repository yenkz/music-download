# Playlist Bridge

Playlist Bridge turns Spotify playlists, Liked Songs, or CSV files into one local music library. Use it to find tracks through Soulseek, review matches, and track downloads in your browser. Playlists supply metadata. The bundled [slskd](https://github.com/slskd/slskd) service handles transfers.

Download and share only files you have permission to obtain or distribute.

[Install](#install-and-start) · [Import a playlist](#import-a-playlist) · [Find and download music](#find-and-download-music) · [Troubleshooting](#troubleshooting) · [Update and back up](#update-and-back-up)

## Install and start

### Prerequisites

- **Docker with Compose.** Start Docker Desktop, or use Docker Engine with the Compose plugin on Linux. Check with `docker compose version` and `docker info`. [Docker installation guide](https://docs.docker.com/compose/install/)
- **A terminal with `make` and Python 3.11 or newer.** Check with `make --version` and `python3 --version`. These commands use a Unix shell. On Windows, use a WSL terminal with Docker Desktop integration. Python on your host runs the setup script. Docker supplies the app runtime.
- **A Soulseek username and password for searches and transfers.** If you already use another Soulseek client with that account, disconnect it before starting slskd. You can try CSV import with these fields blank.
- **A CSV file or a Spotify developer app.** Start with CSV if you want to skip Spotify developer setup.

Download and extract the source archive from the [v0.1.0 release](https://github.com/yenkz/music-download/releases/tag/v0.1.0), or use Git:

```sh
git clone --branch v0.1.0 https://github.com/yenkz/music-download.git
cd music-download
```

Open a terminal in the folder containing `Makefile` and run:

```sh
make setup
```

Open the new `.env` file in a text editor. Fill in the Soulseek credentials you want slskd to use:

```dotenv
SOULSEEK_USERNAME='your-soulseek-username'
SOULSEEK_PASSWORD='your-soulseek-password'
```

Keep these values in single quotes when they contain spaces, `$`, or `#`. Setup generates the slskd API key and local web password, records your user and group IDs, and creates the data folders. Running setup again preserves your settings. Keep `.env` private.

```sh
make up
```

Open [Playlist Bridge](http://127.0.0.1:8765). The first build can take a few minutes. The [slskd dashboard](http://127.0.0.1:5030) uses username `bridge` and the generated `SLSKD_WEB_PASSWORD` from `.env`. These web interfaces bind to your own machine. Docker also publishes TCP port 50300 for Soulseek peer connections.

If your newer Python is available under a versioned command, add `PYTHON=python3.14` to `make setup` and `make up`, using the command installed on your machine.

Use `make down` when you finish. Your library, files, and transfer history persist. Run `make up` again to resume.

## Import a playlist

### Use a CSV

1. Export a playlist or Liked Songs from [Exportify](https://exportify.app/), or make a UTF-8 CSV using the example below. Extract ZIP exports first.
2. In **Import playlist CSVs**, click **Choose CSV files** or drop your files into the app. You can import several playlists at once.
3. Pick the new playlist in the sidebar. Importing adds tracks to your library. Use the download controls when you are ready to search.

For a quick import test, save this as `example.csv`:

```csv
title,artist,album,duration_ms,year,genre,bpm
Example Track,Example Artist,Example Album,180000,2024,House,124
```

Only `title` and `artist` are required for a plain CSV. Include `duration_ms` in milliseconds to help the app compare recordings. It also reads `spotify_id`, `isrc`, `style`, and the usual [Exportify columns](https://github.com/watsonbox/exportify#export-format). Use a distinct filename for each playlist. Reimporting the same name refreshes its membership while preserving the original track records and any collected files.

### Connect Spotify directly

1. Create a Web API app in the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and register this exact redirect URI.

   ```text
   http://127.0.0.1:8765/api/spotify/callback
   ```

2. Copy the dashboard’s **Client ID** into `.env` as `SPOTIFY_CLIENT_ID`. The app uses PKCE with your Client ID. Run `make refresh` if the Docker stack is already running.
3. Open Playlist Bridge via `127.0.0.1` and click **Connect**. After granting access, paste a playlist URL and click **Import playlist**, choose **Browse my playlists**, or click **Import Liked Songs**.

Spotify Development Mode requires an active Premium subscription for the developer app owner. Authorized-user limits apply, and Spotify can restrict playlist contents to playlists the signed-in user owns or collaborates on. If direct import is unavailable, use CSV. [Spotify developer access](https://developer.spotify.com/blog/2026-02-06-update-on-developer-access-and-platform-security) · [Spotify redirect URI rules](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)

Reimporting a Spotify playlist or Liked Songs refreshes its membership. Local Spotify tracks and podcast episodes are skipped. The sidebar shows progress for background genre and tempo lookups when metadata is available.

Imports flag tracks with no duration. Soulseek matches for these tracks require manual approval. Reimport a track with a duration to enable strong matching when the other checks pass.

## Find and download music

1. Select the playlist you imported. The bridge checks your music folders at startup and roughly once a minute, reading tags for new and changed files. Click **Scan local music** for an immediate check. Matched files appear under **Collected**. [Music folders and sharing](#music-folders-and-sharing)
2. Click **Find** on a track to prioritize its search. **Review** shows the filename, duration difference, title and version evidence, format, and the peer's reported availability. Click **Download** to save your choice for the next available slot. From **Review** or **Review search**, you can see why files were filtered, edit the query, and search again.
3. Use search or **Filters** to narrow a playlist batch. Both batch actions include eligible tracks across all pages of the current view. Check individual tracks to limit the batch to your selection.
4. Click **Download without review** to queue strong matches as they are found. Uncertain matches stay in review. To inspect sources before approving them, click **Prepare** and confirm after reviewing, or choose **Confirm as matches are found** while searches run. An approved transfer gets one fallback attempt when a fallback exists and the first attempt definitively fails.
5. Use the queue counts to see what is waiting to search, approved, queued in slskd, downloading, or held for a transfer check. The queue also shows slots used by the bridge and other slskd transfers. Open **Details** for time in the current stage, average download speed, and peer queue position when slskd reports it. **Download batches → Needs attention** shows tracks that need review, have transfer errors, or have a local file to check.

The default preference is FLAC first, then MP3 at 320 kbps. Changing the format, bitrate floor, or duration tolerance rechecks saved choices in review and draft batches. Search again to check files excluded by the earlier settings. An edited query uses one full search window and the same recording checks.

Two optional controls in **Preferences → Download preferences** let you compare search and scheduling behavior.

- **Fast first-pass search** searches for the primary artist and title for up to 7 seconds. If it finds no strong match, the bridge searches by title for the configured full search time and combines the results. At a 5-second search time it runs a single pass. Fast matches can finish sooner, while tracks that need both passes take longer and some late fallback sources can be missed. The switch is off by default.
- **Preferred slots per peer** favors approved sources whose peers are below the target, counting both bridge and other slskd transfers. The scheduler can exceed it when capacity would go unused. The overall transfer limit and priority for individual approvals still apply. The default of 0 disables the target.

**Pause queue** stops new searches and transfer submissions. Searches already in progress finish, and slskd continues handling existing transfers. You can add searches and approve downloads while paused. Click **Resume queue** to start dispatching them.

If a transfer is held, open **Inspect transfer** and click **Check transfer** to look for the existing download in slskd. The bridge keeps the original submission details for recovery. **Retry** is available once a failure is confirmed.

After slskd completes a transfer, **Finalizing** means the bridge is waiting to link the file. **Collected** means the bridge verified a linked file. A missing file shows **Find replacement**, which queues a priority search. If the music folder is inaccessible, the track shows **Drive unavailable**. Reconnect it to let the next scan check the file. The bridge indexes tagged downloads when it links them so future imports can match them by ISRC or tags.

### Filters and duplicate tracks

Use library search to combine terms from the artist, title, and album in any order. For example, `bjork debut human` can find “Human Behaviour” by Björk on *Debut*. Search ignores accents and capitalization.

Filter by artist, title, album, duration, release year, BPM, and included or excluded genres. Exclusion-only genre filters and BPM ranges keep tracks with unknown values by default. Change the missing-metadata options in **Filters**. Use **Add metadata CSV** in that panel to add tags to tracks in the current playlist with matching Spotify IDs or ISRCs.

Playlists share track records and transfer history. The app matches Spotify IDs, ISRC recording IDs, or the same normalized title and artist list with a duration within two seconds. Versions such as live recordings and remixes stay distinct when their metadata identifies them. Missing IDs or duration can leave apparent duplicates. A local scan uses file tags to recognize existing copies and can relink files moved outside the app.

## Music folders and sharing

| Setting in `.env` | Default | Purpose |
| --- | --- | --- |
| `DOWNLOADS_DIR` | `./downloads` | Completed downloads. |
| `INCOMPLETE_DIR` | `./incomplete` | Partial downloads. |
| `LIBRARY_DIR` | `./shared` | Existing music to scan and **share with Soulseek peers**. |
| `DOWNLOAD_SLOTS` | `20` | slskd transfer limit, including transfers started in its dashboard. |
| `DOWNLOAD_SPEED_LIMIT` | `100000` | slskd download limit in KiB/s. |

Leave the default `./shared` folder empty if you only want to scan the downloads folder. To scan and share another library under Docker, set `LIBRARY_DIR` to an existing absolute path. Docker needs access to all configured folders. Apply folder or slskd setting changes with `make up` once ongoing transfers have finished.

The bundled renamer runs automatically and names completed files from their tags using `Artist - Track (Version).ext`. It adds a suffix for filename collisions and retains the original name if usable artist or title tags are missing. Check `make logs SERVICE=download-renamer` for rename results. [Filename rules](https://github.com/yenkz/music-scripts/blob/4067aefedfb5b66058ab9cf6148fb7295bf90298/flatten_music/flatten_music.py)

## Troubleshooting

| What you see | What to check |
| --- | --- |
| Playlist Bridge won’t open | Start Docker, run `make status`, then check `make logs SERVICE=bridge`. Use `http://127.0.0.1:8765`. |
| Docker reports a missing or inaccessible mount | Check that the folders from `.env` exist and that Docker can access them. Run `make config` to validate the configuration. |
| Searches stay queued | Check whether the queue is paused. Open slskd and check its Soulseek connection, or run `make logs SERVICE=slskd`. Check the credentials and disconnect any other client using the same account. |
| A search finds no suitable file | Check the title and duration in the playlist, then review the quality and search time in **Preferences** and retry. Peer availability, bitrate, and file metadata can affect results. |
| An approved download waits | Check whether the queue is paused and use the queue counts to see which transfers occupy slots. The slskd dashboard shows whether a transfer is waiting for a peer’s upload capacity. |
| A download is held for a transfer check | Use **Inspect transfer** to check the original source and refresh its status from slskd. Other approved files can use any available slots while the bridge checks it. |
| Spotify returns 403 or rejects the redirect | Check the developer app owner’s Premium subscription, authorized users, playlist ownership, and the exact callback URI. CSV import works independently of the direct connection. |
| A CSV won’t import | Extract it if necessary and save it as UTF-8 with a header row. The app accepts up to 100 files at once, with a 20 MB limit per file. |
| Matching or downloads work for few peers | If your network permits it, check whether you can forward TCP 50300 from your router to the Docker host. [Soulseek connection FAQ](https://www.slsknet.org/news/faq-page) |

Run `make` to see the available shortcuts. Check logs for credentials, file paths, and personal details before sharing them in a report. [GitHub issues](https://github.com/yenkz/music-download/issues)

## Update and back up

Check [GitHub Releases](https://github.com/yenkz/music-download/releases) for upgrades. With a Git checkout, run `git fetch --tags` and check out the tag for the desired release. With a source archive, extract it separately and copy its contents into the existing project folder, including its dotfiles such as `.env.example`. Keep the same project folder and your existing `.env` and data directories so Compose finds the saved state.

- Use `make refresh` for bridge-only updates or changes to its environment variables, then reload the browser. slskd keeps handling its transfers.
- For slskd updates, shared settings, or mount changes, pause the queue and let active and remotely queued transfers finish in slskd. Bring up the updated stack with `make up` and resume the queue. `make recreate` is available when you need to force-replace the containers. A daemon restart can change your peer queue position.
- Back up `.env`, `data/app/`, `data/slskd/`, the Compose `slskd-data` volume, and any music or partial downloads you want to retain. Stop the services before taking a filesystem copy of the databases. Keep the backup private because it can contain credentials. `docker compose down -v` deletes the volume that holds live slskd transfer history.

<details>
<summary>Upgrade a checkout from before v0.1.0</summary>

On the first startup with the named volume, slskd copies the old databases from `data/slskd/data` into `slskd-data` and keeps the original files as a migration snapshot. Review any transfers whose state is unresolved in the slskd dashboard.

If you customized `data/slskd/slskd.yml`, add the `integrations.scripts.rename_completed_download` entry from the [default config](scripts/slskd.default.yml). For the flat downloads layout, set `transfers.download.destination.subdirectory` to the quoted string `'{}'` and `exists` to `rename`.

If the old macOS renamer LaunchAgent is installed, let pending renames finish, then unload it before starting the Compose renamer. Move the plist out of `~/Library/LaunchAgents` so it stays disabled at login.

```sh
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.music-download.rename-completed.plist"
```

</details>

## Advanced options

<details>
<summary>Run the bridge outside Docker on macOS</summary>

After setup, `make local` runs the bridge in a local Python virtual environment and starts slskd and the renamer in Docker. Stop the Docker bridge first if it already occupies port 8765 (`docker compose stop bridge`). Press Ctrl+C to stop the local bridge and use `make down` to stop the remaining services.

Native scans use `DOWNLOADS_DIR` by default. Set `MUSIC_DIRS` to a semicolon-separated list to scan other folders in native mode. `LIBRARY_DIR` still defines the separate slskd share.

</details>

<details>
<summary>Build a local genre catalog</summary>

Imports can fill metadata in the background using a local catalog built from [Beatport snapshots](https://www.kaggle.com/datasets/mcfurland/10-m-beatport-tracks-spotify-audio-features), [Discogs dumps](https://data.discogs.com/), a [MusicBrainz artist extract](https://github.com/aydearcas/Soundlore/tree/main/sources), and verified Bandcamp metadata CSVs. Include the sources you have. Beatport also accepts the ZIP containing `bp_track.csv`.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m app.genre_catalog \
  --beatport snapshots/bp_track.csv snapshots/bp_genre.csv snapshots/bp_subgenre.csv \
  --discogs snapshots/discogs_masters.xml.gz \
  --musicbrainz snapshots/artist_genres_extract.jsonl.gz snapshots/musicbrainz_genres.json \
  --bandcamp-csv snapshots/verified-bandcamp-styles.csv
```

The command replaces `data/app/genre-catalog.sqlite3`, so pass all sources you want in the finished catalog. Pass `--bandcamp-csv` once per verified CSV. Optional online lookups can fill remaining gaps via recording IDs. Set `APPLE_MUSIC_DEVELOPER_TOKEN` and, optionally, `APPLE_MUSIC_STOREFRONT` (defaults to `us`), or set `GENRE_LOOKUP_DEEZER=true`. Restart the bridge after changing those settings. [Apple Music ISRC lookup](https://developer.apple.com/documentation/applemusicapi/get-multiple-catalog-songs-by-isrc)

</details>

Development and verification notes are in [AGENTS.md](AGENTS.md). Planned improvements and benchmarks are in [ROADMAP.md](ROADMAP.md).
