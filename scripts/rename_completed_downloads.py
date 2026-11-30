"""Apply flatten-music's filename rules to slskd completions on macOS."""

import argparse
import ctypes
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
import time

from flatten_music.flatten_music import (
    AUDIO_EXTENSIONS,
    collision_safe_name,
    filename_key,
    is_collision_variant,
    music_filename,
    read_metadata,
)
from mutagen import File as mutagen_file


def rename_without_overwrite(source: Path, destination: Path) -> None:
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    rename_excl = 0x00000004  # macOS RENAME_EXCL
    if rename(os.fsencode(source), os.fsencode(destination), rename_excl):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def rename_download(event: dict, downloads: Path) -> None:
    if event['type'] != 'DownloadFileComplete':
        raise ValueError('expected a completed download event')
    relative = PurePosixPath(event['localFilename']).relative_to('/downloads')
    if not relative.parts or '..' in relative.parts:
        raise ValueError('invalid download path')

    source = downloads.joinpath(*relative.parts)
    if source.suffix.lower() not in AUDIO_EXTENSIONS:
        return
    original = source.lstat()
    if not stat.S_ISREG(original.st_mode) or source.resolve(strict=True) != source:
        raise ValueError('download path must be a regular file without symlinks')
    if original.st_size != event['transfer']['size']:
        raise ValueError('download size differs from the completed transfer')

    metadata = read_metadata(source, mutagen_file)
    if metadata is None:
        return
    name = music_filename(metadata, source.suffix)
    if filename_key(source.name) == filename_key(name) or is_collision_variant(source.name, name):
        return

    occupied = {filename_key(entry.name) for entry in source.parent.iterdir()}
    while True:
        destination = source.with_name(collision_safe_name(name, occupied))
        current = source.lstat()
        if (current.st_ino, current.st_ctime_ns) != (original.st_ino, original.st_ctime_ns):
            raise ValueError('download changed while its metadata was being read')
        try:
            rename_without_overwrite(source, destination)
        except FileExistsError:
            continue
        print(f'Renamed {source.name!r} to {destination.name!r}', flush=True)
        return


def drain_queue(downloads: Path, queue: Path, handled: Path) -> None:
    for entry in sorted(queue.glob('*.json')):
        archived = handled / entry.name
        if archived.exists():
            entry.unlink()
            continue
        try:
            rename_download(json.loads(entry.read_text(encoding='utf-8')), downloads)
        except (OSError, KeyError, TypeError, ValueError) as error:
            print(f'{entry.name}: {error}', file=sys.stderr, flush=True)
        entry.replace(archived)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('downloads', type=Path)
    parser.add_argument('queue', type=Path)
    parser.add_argument('--watch', action='store_true', help='wait for new completions')
    args = parser.parse_args()
    downloads = args.downloads.resolve()
    handled = args.queue.parent / 'handled'
    handled.mkdir(mode=0o700, exist_ok=True)
    while True:
        drain_queue(downloads, args.queue, handled)
        if not args.watch:
            return
        time.sleep(1)


if __name__ == '__main__':
    main()
