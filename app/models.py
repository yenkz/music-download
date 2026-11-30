import re
import unicodedata
from dataclasses import dataclass, field
from math import isfinite

from pydantic import BaseModel, Field, PositiveInt, model_validator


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


def isrc_key(value: str) -> str:
    return re.sub('[^A-Z0-9]', '', value.upper())


def release_year(value) -> int | None:
    match = re.match(r'^([1-9][0-9]{3})(?:$|[-/])', str(value).strip())
    return int(match[1]) if match else None


def tempo(value) -> float | None:
    try:
        bpm = float(str(value).strip().replace(',', '.'))
    except ValueError:
        return None
    return bpm if isfinite(bpm) and bpm > 0 else None


def genre_tags(values) -> list[str]:
    if isinstance(values, str):
        values = re.split(r'[,;|]', values)
    tags = {}
    for value in values or ():
        if isinstance(value, str) and (key := normalize(value)):
            tags.setdefault(key, value.strip())
    return list(tags.values())


class TrackScope(BaseModel):
    playlist_id: PositiveInt | None = None
    status: str | None = None
    query: str = Field('', max_length=500)
    title: str = Field('', max_length=500)
    album: str = Field('', max_length=500)
    artist: str = Field('', max_length=2000)
    genre: str = Field('', max_length=2000)
    exclude_genre: str = Field('', max_length=2000)
    duration_from: int | None = Field(None, ge=0, le=2**53 - 1)
    duration_to: int | None = Field(None, ge=0, le=2**53 - 1)
    year_from: int | None = Field(None, ge=1000, le=9999)
    year_to: int | None = Field(None, ge=1000, le=9999)
    bpm_from: float | None = Field(None, gt=0, allow_inf_nan=False)
    bpm_to: float | None = Field(None, gt=0, allow_inf_nan=False)
    include_unknown: bool = False
    keep_unknown_bpm: bool = False
    keep_unknown_genre: bool = False

    @model_validator(mode='after')
    def check_ranges(self):
        if self.duration_from is not None and self.duration_to is not None and self.duration_from > self.duration_to:
            raise ValueError('Minimum track length must be below or equal to maximum track length.')
        if self.year_from is not None and self.year_to is not None and self.year_from > self.year_to:
            raise ValueError('The starting year must be before or equal to the ending year.')
        if self.bpm_from is not None and self.bpm_to is not None and self.bpm_from > self.bpm_to:
            raise ValueError('Minimum BPM must be below or equal to maximum BPM.')
        return self


@dataclass
class Track:
    title: str
    artists: list[str]
    album: str = ''
    duration_ms: int = 0
    spotify_id: str = ''
    isrc: str = ''
    release_year: int | None = None
    genres: list[str] = field(default_factory=list)
    bpm: float | None = None
    spotify_artist_id: str = ''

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
            yield 'isrc', isrc_key(self.isrc)
