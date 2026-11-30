"""Apply flatten-music's filename rules to completed slskd downloads."""

import argparse
import ctypes
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
import tempfile
import time
import uuid

from flatten_music_rules import (
    AUDIO_EXTENSIONS,
    collision_safe_name,
    filename_key,
    is_collision_variant,
    music_filename,
    read_metadata,
)
from mutagen import File as mutagen_file


def rename_without_overwrite(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        rename = libc.renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        rename_excl = 0x00000004
        result = rename(os.fsencode(source), os.fsencode(destination), rename_excl)
    else:
        rename = libc.renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        at_fdcwd = -100
        rename_noreplace = 1
        result = rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(destination), rename_noreplace)
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def save_destination(entry: Path, event: dict, destination: Path, downloads: Path, info: os.stat_result) -> None:
    event['localFile'] = {'path': destination.relative_to(downloads).as_posix(),
                          'device': info.st_dev, 'inode': info.st_ino, 'mtimeNs': info.st_mtime_ns}
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=entry.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            json.dump(event, temporary)
            temporary.close()
            temporary_path.replace(entry)
        finally:
            temporary_path.unlink(missing_ok=True)


def matches_destination(plan: dict, info: os.stat_result) -> bool:
    return (info.st_dev, info.st_ino, info.st_mtime_ns) == (plan['device'], plan['inode'], plan['mtimeNs'])


def rename_download(entry: Path, event: dict, downloads: Path) -> None:
    if event['type'] != 'DownloadFileComplete':
        raise ValueError('expected a completed download event')
    relative = PurePosixPath(event['localFilename']).relative_to('/downloads')
    if not relative.parts or '..' in relative.parts:
        raise ValueError('invalid download path')

    source = downloads.joinpath(*relative.parts)
    if source.suffix.lower() not in AUDIO_EXTENSIONS:
        return
    if planned := event.get('localFile'):
        destination = downloads / planned['path']
        if destination.parent != source.parent or destination.name == '..':
            raise ValueError('invalid recorded destination')
        try:
            current = destination.lstat()
        except FileNotFoundError:
            pass
        else:
            if (matches_destination(planned, current) and stat.S_ISREG(current.st_mode)
                    and destination.resolve(strict=True) == destination and current.st_size == event['transfer']['size']):
                # The rename already happened, or the file kept its original name.
                return
    original = source.lstat()
    if not stat.S_ISREG(original.st_mode) or source.resolve(strict=True) != source:
        raise ValueError('download path must be a regular file without symlinks')
    if original.st_size != event['transfer']['size']:
        raise ValueError('download size differs from the completed transfer')
    if planned and not matches_destination(planned, original):
        raise ValueError('download changed before the recorded rename could finish')

    metadata = read_metadata(source, mutagen_file)
    name = music_filename(metadata, source.suffix) if metadata else source.name
    current = source.lstat()
    if (current.st_dev, current.st_ino, current.st_ctime_ns) != (original.st_dev, original.st_ino, original.st_ctime_ns):
        raise ValueError('download changed while its metadata was being read')
    if filename_key(source.name) == filename_key(name) or is_collision_variant(source.name, name):
        save_destination(entry, event, source, downloads, original)
        return

    occupied = {filename_key(entry.name) for entry in source.parent.iterdir()}
    while True:
        destination = source.with_name(collision_safe_name(name, occupied))
        # A restarted watcher can verify this destination if the rename already happened.
        save_destination(entry, event, destination, downloads, original)
        current = source.lstat()
        if (current.st_dev, current.st_ino, current.st_ctime_ns) != (original.st_dev, original.st_ino, original.st_ctime_ns):
            raise ValueError('download changed while its metadata was being read')
        try:
            rename_without_overwrite(source, destination)
        except FileExistsError:
            continue
        print(f'Renamed {source.name!r} to {destination.name!r}', flush=True)
        return


def drain_queue(downloads: Path, queue: Path, handled: Path) -> None:
    for entry in sorted(queue.glob('*.json')):
        try:
            event = json.loads(entry.read_text(encoding='utf-8'))
            transfer_id = uuid.UUID(event['transfer']['id'])
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
            print(f'{entry.name}: {error}', file=sys.stderr, flush=True)
            entry.replace(handled / entry.name)
            continue
        archived = handled / f'{transfer_id}.json'
        if archived.exists() or (handled / entry.name).exists():
            entry.unlink()
            continue
        try:
            rename_download(entry, event, downloads)
        except (OSError, KeyError, TypeError, ValueError) as error:
            print(f'{entry.name}: {error}', file=sys.stderr, flush=True)
            entry.replace(handled / entry.name)
        else:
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
