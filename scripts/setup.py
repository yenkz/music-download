#!/usr/bin/env python3
"""Generate private local configuration; existing values are never overwritten."""
import argparse
import os
from pathlib import Path
import secrets


ROOT = Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spotify-client-id', default='')
    args = parser.parse_args()
    os.umask(0o077)
    for directory in ('data/app', 'data/slskd', 'data/slskd/data', 'data/slskd/post-download',
                      'downloads', 'incomplete', 'shared'):
        (ROOT / directory).mkdir(parents=True, exist_ok=True)
    slskd_config = ROOT / 'data/slskd/slskd.yml'
    try:
        with slskd_config.open('x') as config:
            config.write(
                "transfers:\n"
                "  download:\n"
                "    destination:\n"
                "      subdirectory: '{}'\n"
                "      exists: rename\n"
            )
    except FileExistsError:
        pass
    path = ROOT / '.env'
    if path.exists():
        path.chmod(0o600)
        print('.env already exists; kept all existing values.')
    else:
        template = (ROOT / '.env.example').read_text()
        replacements = {
            'SPOTIFY_CLIENT_ID': args.spotify_client_id,
            'SLSKD_API_KEY': secrets.token_hex(32),
            'SLSKD_WEB_PASSWORD': secrets.token_urlsafe(24),
            'LOCAL_UID': str(os.getuid()), 'LOCAL_GID': str(os.getgid()),
        }
        lines = []
        for line in template.splitlines():
            key = line.split('=', 1)[0]
            lines.append(key+'='+replacements[key] if key in replacements else line)
        path.write_text('\n'.join(lines)+'\n')
        path.chmod(0o600)
        print('Created .env with random slskd credentials and your local UID/GID.')
    print('Add your Soulseek username/password to .env, then run docker compose up -d --build.')
    print('App: http://127.0.0.1:8765 · slskd: http://127.0.0.1:5030')


if __name__ == '__main__':
    main()
