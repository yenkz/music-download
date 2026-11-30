import re
from pathlib import PureWindowsPath

from .models import normalize


VERSIONS = {'live', 'remix', 'mix', 'dub', 'vip', 'rework', 'bootleg', 'radio', 'version', 'acoustic', 'instrumental', 'karaoke', 'cover', 'edit', 'extended', 'demo', 'remaster', 'remastered'}


def contains_phrase(phrase, text):
    return (' '+phrase+' ') in (' '+text+' ')


def exact_file_title(stem, title, artist):
    # Album rips often prefix a track number or put the artist before a spaced dash.
    names = {normalize(stem)}
    prefix, separator, suffix = stem.rpartition(' - ')
    if separator and contains_phrase(artist, normalize(prefix)):
        names.add(normalize(suffix))
    names |= {re.sub(r'^\d{1,3} ', '', name) for name in names}
    return bool(names & {title, f'{artist} {title}'})


def rank_candidates(track: dict, responses: list[dict], settings: dict) -> list[dict]:
    title = normalize(track['title'])
    artist = normalize(track['artists'][0])
    expected_versions = set(title.split()) & VERSIONS
    quality = settings['quality']
    candidates, seen = [], set()
    for peer in responses:
        username = peer.get('username', '')
        if not username:
            continue
        for file in peer.get('files', []):
            filename = file.get('filename', '')
            if file.get('isLocked') or not file.get('size') or (username, filename) in seen:
                continue
            path = PureWindowsPath(filename)
            extension = path.suffix.casefold().lstrip('.')
            if extension not in {'flac', 'mp3', 'm4a', 'ogg', 'opus', 'wav', 'aiff'}:
                continue
            bitrate = file.get('bitRate') or 0
            if quality == 'flac_mp3' and (extension not in {'flac', 'mp3'} or (extension == 'mp3' and bitrate < settings['min_bitrate'])):
                continue
            if quality == 'mp3' and (extension != 'mp3' or bitrate < settings['min_bitrate']):
                continue
            # The artist may be in a parent directory; the title must be in the filename.
            stem = path.stem
            basename = normalize(stem)
            if not contains_phrase(title, basename):
                continue
            length = file.get('length') or 0
            delta = abs(length - track['duration_ms'] / 1000) if length and track['duration_ms'] else None
            if delta is not None and delta > settings['duration_tolerance']:
                continue
            artist_match = contains_phrase(artist, normalize(filename))
            # Preserve versions, including a named remix whose filename lacks the word remix.
            versions_match = (set(basename.split()) & VERSIONS) == expected_versions
            strong = artist_match and versions_match and delta is not None and exact_file_title(stem, title, artist)
            score = 65 + (20 if artist_match else 0) + (10 if delta is not None else 0) + (5 if versions_match else -20)
            candidates.append({'username': username, 'filename': filename, 'size': file['size'],
                'format': extension, 'bitrate': bitrate, 'length': length, 'duration_delta': round(delta, 1) if delta is not None else None,
                'free_slot': peer.get('hasFreeUploadSlot', False), 'queue_length': peer.get('queueLength', 0),
                'upload_speed': peer.get('uploadSpeed', 0), 'score': score, 'strong': strong})
            seen.add((username, filename))
    candidates.sort(key=lambda c: (c['strong'], c['score'], quality == 'flac_mp3' and c['format'] == 'flac',
                                     c['free_slot'], -c['queue_length'], c['upload_speed']), reverse=True)
    return candidates[:30]
