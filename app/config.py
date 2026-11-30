import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


DEFAULT_DOWNLOAD_SLOTS = 20


@dataclass
class Config:
    data_dir: Path
    music_dirs: list[Path]
    slskd_url: str
    slskd_api_key: str
    spotify_client_id: str
    spotify_redirect_uri: str
    apple_music_token: str = ''
    apple_music_storefront: str = 'us'
    genre_deezer_enabled: bool = False
    slskd_download_slots: int = DEFAULT_DOWNLOAD_SLOTS
    downloads_dir: Path | None = None
    completion_dir: Path | None = None

    @classmethod
    def from_env(cls):
        load_dotenv()
        storefront = os.getenv('APPLE_MUSIC_STOREFRONT', 'us').strip().lower()
        downloads_dir = Path(os.getenv('DOWNLOADS_DIR', './downloads')).expanduser()
        music_dirs = os.getenv('MUSIC_DIRS')
        return cls(
            Path(os.getenv('APP_DATA_DIR', './data/app')),
            [downloads_dir] if music_dirs is None else [Path(p).expanduser() for p in music_dirs.split(';') if p],
            os.getenv('SLSKD_URL', 'http://127.0.0.1:5030').rstrip('/'),
            os.getenv('SLSKD_API_KEY', ''),
            os.getenv('SPOTIFY_CLIENT_ID', ''),
            os.getenv('SPOTIFY_REDIRECT_URI', 'http://127.0.0.1:8765/api/spotify/callback'),
            os.getenv('APPLE_MUSIC_DEVELOPER_TOKEN', ''),
            storefront if storefront.isascii() and len(storefront) == 2 and storefront.isalpha() else 'us',
            os.getenv('GENRE_LOOKUP_DEEZER', '').strip().lower() in {'1', 'true', 'yes'},
            int(os.getenv('DOWNLOAD_SLOTS') or DEFAULT_DOWNLOAD_SLOTS),
            downloads_dir,
            Path(os.getenv('SLSKD_COMPLETION_DIR', './data/slskd/post-download/handled')).expanduser(),
        )
