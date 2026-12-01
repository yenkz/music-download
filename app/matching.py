import re
from collections import Counter
from pathlib import PureWindowsPath

from .models import normalize


VERSIONS = {'live', 'remix', 'mix', 'dub', 'vip', 'rework', 'bootleg', 'radio', 'version', 'acoustic', 'instrumental', 'karaoke', 'cover', 'edit', 'extended', 'demo', 'remaster', 'remastered'}
FORMATS = {'flac', 'mp3', 'm4a', 'ogg', 'opus', 'wav', 'aiff'}
MATCH_SETTINGS = ('quality', 'min_bitrate', 'duration_tolerance')


def matching_preferences(settings):
    return tuple(settings[key] for key in MATCH_SETTINGS)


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


def assess_candidates(track, files, settings):
    title = normalize(track['title'])
    artist = normalize(track['artists'][0])
    expected_versions = set(title.split()) & VERSIONS
    quality = settings['quality']
    rejected = Counter()
    candidates = []
    for candidate in files:
        if not candidate['username'] or not candidate['size'] or candidate.get('locked'):
            rejected['unavailable'] += 1
            continue
        extension = candidate['format']
        if (extension not in FORMATS or (quality == 'mp3' and extension != 'mp3')
                or (quality == 'flac_mp3' and extension not in {'flac', 'mp3'})):
            rejected['format'] += 1
            continue
        if quality != 'any' and extension == 'mp3' and candidate['bitrate'] < settings['min_bitrate']:
            rejected['bitrate'] += 1
            continue
        stem = PureWindowsPath(candidate['filename']).stem
        basename = normalize(stem)
        if not contains_phrase(title, basename):
            rejected['title'] += 1
            continue
        length = candidate['length']
        delta = abs(length - track['duration_ms'] / 1000) if length and track['duration_ms'] else None
        if delta is not None and delta > settings['duration_tolerance']:
            rejected['duration'] += 1
            continue
        # The artist may be in a parent directory; the title must be in the filename.
        artist_match = contains_phrase(artist, normalize(candidate['filename']))
        versions = set(basename.split()) & VERSIONS
        versions_match = versions == expected_versions
        exact = exact_file_title(stem, title, artist)
        strong = artist_match and versions_match and delta is not None and exact
        score = 65 + (20 if artist_match else 0) + (10 if delta is not None else 0) + (5 if versions_match else -20)
        candidates.append(candidate | {
            'duration_delta': round(delta, 2) if delta is not None else None,
            'artist_match': artist_match, 'title_exact': exact, 'version_match': versions_match,
            'version_tokens': sorted(versions), 'expected_version_tokens': sorted(expected_versions),
            'score': score, 'strong': strong,
        })
    candidates.sort(key=lambda c: (c['strong'], c['score'], quality == 'flac_mp3' and c['format'] == 'flac',
                                     c['free_slot'], -c['queue_length'], c['upload_speed']), reverse=True)
    unique = {}
    for candidate in candidates:
        unique.setdefault((candidate['username'], candidate['filename']), candidate)
    ranked = list(unique.values())
    shortlist = ranked[:30]
    if len(ranked) > len(shortlist) and shortlist[-1]['strong']:
        best_peer = shortlist[0]['username']
        if all(candidate['username'] == best_peer for candidate in shortlist):
            fallback = next((candidate for candidate in ranked[30:]
                             if candidate['strong'] and candidate['username'] != best_peer), None)
            if fallback:
                shortlist[-1] = fallback
    return shortlist, dict(rejected)


def search_matches(track, responses, settings):
    files = (
        {'username': peer.get('username') or '', 'filename': file.get('filename') or '',
         'size': file.get('size') or 0, 'locked': bool(file.get('isLocked')),
         'format': PureWindowsPath(file.get('filename') or '').suffix.casefold().lstrip('.'),
         'bitrate': file.get('bitRate') or 0, 'length': file.get('length') or 0,
         'free_slot': bool(peer.get('hasFreeUploadSlot')), 'queue_length': peer.get('queueLength') or 0,
         'upload_speed': peer.get('uploadSpeed') or 0}
        for peer in responses for file in peer.get('files', [])
    )
    candidates, rejected = assess_candidates(track, files, settings)
    for candidate in candidates:
        candidate.pop('locked')
    return candidates, rejected


def rank_candidates(track, responses, settings):
    return search_matches(track, responses, settings)[0]


def approved_sources(candidates):
    strong = [item for item in candidates if item['strong']]
    if not strong:
        return None, None
    best = strong[0]
    fallback = next((item for item in strong[1:] if item['username'] != best['username']), None)
    return best, fallback or (strong[1] if len(strong) > 1 else None)
