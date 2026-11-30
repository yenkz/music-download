import re
import unicodedata
from dataclasses import dataclass


def normalize(value: str) -> str:
    value = unicodedata.normalize('NFKD', value.casefold())
    value = ''.join(c for c in value if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[^\W_]+', value, re.UNICODE))


def spotify_id(value: str, kind: str = 'track') -> str:
    match = re.fullmatch(r'[A-Za-z0-9]{22}', value.strip())
    if match:
        return match[0]
    match = re.search(rf'(?:spotify:{kind}:|open\.spotify\.com/(?:intl-[^/]+/)?{kind}/)([A-Za-z0-9]{{22}})(?:[/?#]|$)', value)
    return match[1] if match else ''


@dataclass
class Track:
    title: str
    artists: list[str]
    album: str = ''
    duration_ms: int = 0
    spotify_id: str = ''
    isrc: str = ''

    @property
    def metadata_key(self) -> str:
        return normalize(self.title) + '|' + '|'.join(sorted(normalize(a) for a in self.artists))

    @property
    def artist(self) -> str:
        return '; '.join(self.artists)

    def identities(self):
        if self.spotify_id:
            yield 'spotify', self.spotify_id
        if self.isrc:
            yield 'isrc', re.sub('[^A-Z0-9]', '', self.isrc.upper())
