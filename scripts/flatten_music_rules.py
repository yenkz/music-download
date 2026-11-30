"""Filename rules from yenkz/music-scripts at 4067aefedfb5b66058ab9cf6148fb7295bf90298."""

from __future__ import annotations

import re
import sys
import unicodedata
from dataclasses import dataclass
from html import unescape
from html.entities import html5
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


AUDIO_EXTENSIONS = {
    ".aac",
    ".aif",
    ".aiff",
    ".alac",
    ".ape",
    ".dsf",
    ".flac",
    ".m4a",
    ".m4b",
    ".mp3",
    ".mp4",
    ".mpc",
    ".ogg",
    ".oga",
    ".opus",
    ".wav",
    ".wma",
    ".wv",
}

INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
UNUSABLE_TAG_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffd]")
HTML_ENTITY = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]*);")
# Legacy tag readers can expose Windows-1252 punctuation as control characters.
WINDOWS_1252_CONTROLS = bytes(range(0x80, 0xA0)).decode("cp1252", errors="replace")
WINDOWS_1252_BYTES = {
    char: byte
    for byte, char in enumerate(WINDOWS_1252_CONTROLS, 0x80)
    if char != "\ufffd"
}
WINDOWS_1252_TRANSLATION = dict(enumerate(WINDOWS_1252_CONTROLS, 0x80))
UTF8_CONTINUATION = rf"[\x80-\xbf{re.escape(''.join(WINDOWS_1252_BYTES))}]"
MISDECODED_UTF8 = re.compile(
    # Limit two-byte matches to common mojibake prefixes. A pair like É’ is valid text.
    rf"[ÂÃÄÅ]{UTF8_CONTINUATION}"
    rf"|[\xe0-\xef]{UTF8_CONTINUATION}{{2}}"
    rf"|[\xf0-\xf4]{UTF8_CONTINUATION}{{3}}"
)
WEB_ADDRESS = (
    r"(?:https?://)?(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:[a-z]{2}|com|net|org|info|biz)(?:[/?#][^\s()[\]]*)?"
)
BRACKETED_WEB_ADDRESS = rf"(?:\({WEB_ADDRESS}\)|\[{WEB_ADDRESS}\])"
WEB_CREDIT_ONLY = re.compile(
    rf"{WEB_ADDRESS}|{BRACKETED_WEB_ADDRESS}", re.IGNORECASE | re.ASCII
)
TRAILING_WEB_CREDIT = re.compile(
    rf"(?:\s*(?:[-–—@]\s+)?{BRACKETED_WEB_ADDRESS}"
    rf"|\s+(?:[-–—@]\s+|(?=https?://|www\.)){WEB_ADDRESS}"
    rf"|(?<=[)\]])\s+{WEB_ADDRESS})$",
    re.IGNORECASE | re.ASCII,
)
TRAILING_VERSION = re.compile(r"^(?P<title>.+?)\s*\((?P<version>[^()]*)\)\s*$")
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


@dataclass(frozen=True)
class Metadata:
    artist: str
    title: str
    version: str | None = None


def decode_html_entity(match: re.Match[str]) -> str:
    entity = match[0]
    if entity.startswith("&#"):
        return unescape(entity)
    return html5.get(entity[1:], entity)


def decode_mojibake(match: re.Match[str]) -> str:
    """Recover one UTF-8 character misread as Latin-1 or Windows-1252."""
    text = match[0]
    encoded = bytes(WINDOWS_1252_BYTES.get(char, ord(char)) for char in text)
    try:
        return encoded.decode("utf-8")
    except UnicodeDecodeError:
        return text


def clean_text(value: Any) -> str | None:
    """Return the first useful tag value as normalized text."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    if hasattr(value, "text"):
        value = value.text
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if value is None:
        return None
    text = unicodedata.normalize("NFC", HTML_ENTITY.sub(decode_html_entity, str(value)))
    # Each repair shortens the text. Repeating also fixes multiple misdecodings.
    while (decoded := MISDECODED_UTF8.sub(decode_mojibake, text)) != text:
        text = decoded
    text = " ".join(text.translate(WINDOWS_1252_TRANSLATION).split())
    if not text or UNUSABLE_TAG_CHARS.search(text):
        return None
    return text


def first_tag(tags: Mapping[str, Any] | None, keys: Iterable[str]) -> str | None:
    if not tags:
        return None
    lowercase_keys = {str(key).lower(): key for key in tags.keys()}
    for wanted in keys:
        actual = lowercase_keys.get(wanted.lower())
        if actual is not None:
            value = clean_text(tags.get(actual))
            if value:
                return value
    return None


def strip_download_credits(text: str | None) -> str | None:
    """Remove standalone or clearly delimited trailing website credits."""
    if text is None or "." not in text:
        return text
    while match := TRAILING_WEB_CREDIT.search(text):
        text = text[:match.start()].rstrip()
    if not text or WEB_CREDIT_ONLY.fullmatch(text):
        return None
    return text


def read_metadata(path: Path, mutagen_file: Callable[..., Any]) -> Metadata | None:
    """Read common artist/title/version fields through Mutagen."""
    try:
        audio = mutagen_file(path, easy=True)
    except Exception as error:  # Mutagen raises format-specific exceptions.
        print(f"warning: cannot read metadata from {path}: {error}", file=sys.stderr)
        return None

    tags = getattr(audio, "tags", None) if audio is not None else None
    # Some containers, including WAV and AIFF, expose native ID3 frame names
    # even when Mutagen is opened with easy=True.
    artist = first_tag(tags, ("artist", "albumartist", "author", "tpe1", "tpe2"))
    title = strip_download_credits(first_tag(tags, ("title", "tit2")))
    version = strip_download_credits(
        first_tag(tags, ("version", "mix", "remix", "subtitle", "tit3"))
    )
    if not artist or not title:
        return None

    # Electronic-music files commonly store the mix/version at the end of TITLE.
    title_match = TRAILING_VERSION.match(title)
    if title_match:
        title = title_match.group("title").strip()
        title_version = title_match.group("version").strip()
        version = version or title_version or None

    return Metadata(artist=artist, title=title, version=version)


def sanitize_component(text: str) -> str:
    """Make metadata safe as one cross-platform filename component."""
    text = INVALID_FILENAME_CHARS.sub("-", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        return "Unknown"
    if text.upper() in WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    return text


def truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip(" .")


def music_filename(metadata: Metadata, suffix: str) -> str:
    artist = sanitize_component(metadata.artist)
    title = sanitize_component(metadata.title)
    stem = f"{artist} - {title}"
    if metadata.version:
        stem += f" ({sanitize_component(metadata.version)})"

    # Most filesystems cap a filename at 255 bytes. Leave room for the extension.
    suffix = suffix.lower()
    stem = truncate_utf8(stem, max(1, 240 - len(suffix.encode("utf-8"))))
    return f"{stem}{suffix}"


def filename_key(name: str) -> str:
    """Compare names like a typical case- and Unicode-insensitive filesystem."""
    return unicodedata.normalize("NFD", name).casefold()


def collision_safe_name(name: str, occupied: set[str]) -> str:
    """Return a case-insensitively unique name, without overwriting anything."""
    if filename_key(name) not in occupied:
        occupied.add(filename_key(name))
        return name

    path = Path(name)
    counter = 2
    while True:
        candidate = f"{path.stem} [{counter}]{path.suffix}"
        if filename_key(candidate) not in occupied:
            occupied.add(filename_key(candidate))
            return candidate
        counter += 1


def is_collision_variant(current: str, desired: str) -> bool:
    """Return whether current is desired with a generated `` [N]`` suffix."""
    current_path = Path(current)
    desired_path = Path(desired)
    if filename_key(current_path.suffix) != filename_key(desired_path.suffix):
        return False
    current_stem = filename_key(current_path.stem)
    desired_stem = re.escape(filename_key(desired_path.stem))
    return re.fullmatch(rf"{desired_stem} \[(?:[2-9]|[1-9]\d+)\]", current_stem) is not None
