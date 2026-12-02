"""Safe filename generation and atomic replay downloading."""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .client import clean_text, valid_create_time

DEFAULT_TIMEOUT = 30.0
CHUNK_SIZE = 64 * 1024
MAX_COMPONENT_LENGTH = 80
MAX_FILENAME_LENGTH = 180
MAX_PLAYER_LENGTH = 40
MAX_MAP_LENGTH = 60
UNKNOWN_TIME = "unknown"

_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_MD5_RE = re.compile(r"[0-9a-fA-F]{32}")
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class DownloadError(Exception):
    """A replay download failed."""


class Md5MismatchError(DownloadError):
    """The downloaded bytes do not match the expected MD5."""


def sanitize_filename(text: str, max_length: int = MAX_COMPONENT_LENGTH) -> str:
    """Make `text` safe as a single Windows file name component.

    Illegal characters (`<>:"/\\|?*` and control characters) become `_`,
    whitespace runs collapse to one space, trailing dots/spaces are removed,
    reserved device names (CON, NUL, ...) get a `_` prefix, and the result is
    cut to `max_length` characters. Never returns an empty string.
    """
    cleaned = _ILLEGAL_CHARS_RE.sub("_", str(text if text is not None else ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if cleaned.split(".")[0].upper() in _RESERVED_NAMES:
        cleaned = "_" + cleaned
    cleaned = cleaned[: max(1, max_length)].rstrip(" .")
    return cleaned or "_"


def _format_create_time(value: Any) -> str:
    seconds = valid_create_time(value)
    if seconds is None:
        return UNKNOWN_TIME
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    except (OverflowError, OSError, ValueError):
        return UNKNOWN_TIME


def _short_match_id(match_id: Any, url: Any = None) -> str:
    raw = match_id if isinstance(match_id, str) else ""
    raw = re.sub(r"^MM-", "", raw.strip(), flags=re.IGNORECASE)
    short = re.sub(r"[^0-9A-Za-z]", "", raw)[:8]
    if short:
        return short
    if isinstance(url, str) and url.strip():
        return hashlib.sha1(url.strip().encode("utf-8")).hexdigest()[:8].upper()
    return "noid"


def _sanitize_component(text: Any, max_length: int) -> str:
    """Sanitize one piece of a longer file name (not the whole name).

    Unlike `sanitize_filename`, leading/trailing dots are kept (`._.13` stays
    `._.13`) because the piece is never at the start or end of the final name,
    where Windows would strip or reject them. Returns "" for empty input.
    """
    cleaned = _ILLEGAL_CHARS_RE.sub("_", str(text if text is not None else ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_length].strip()


def _race_letter(race: Any) -> str:
    cleaned = clean_text(race) if isinstance(race, str) else ""
    return cleaned[:1].upper()


def _player_label(name: str, race: Any) -> tuple[str, str]:
    letter = _race_letter(race)
    return name, f"({letter})" if letter else ""


def _matchup_parts(entry: dict[str, Any], toon: str) -> list[tuple[str, str]]:
    """`[(name, race_suffix)]`: tracked player first, then the opponent when known."""
    players = [p for p in (entry.get("players") or []) if isinstance(p, dict)]
    wanted = clean_text(toon).casefold()
    tracked = next(
        (p for p in players if clean_text(p.get("toon") or "").casefold() == wanted), None
    )
    tracked_label = _player_label(
        _sanitize_component(clean_text(tracked["toon"]), MAX_PLAYER_LENGTH)
        if tracked
        else _sanitize_component(toon, MAX_PLAYER_LENGTH),
        tracked.get("race") if tracked else None,
    )
    if tracked is None or len(players) != 2:
        return [tracked_label]
    opponent = next(p for p in players if p is not tracked)
    opponent_name = _sanitize_component(clean_text(opponent.get("toon") or ""), MAX_PLAYER_LENGTH)
    if not opponent_name:
        return [tracked_label]
    return [tracked_label, _player_label(opponent_name, opponent.get("race"))]


def _result_letter(result: Any) -> str:
    value = result.strip().casefold() if isinstance(result, str) else ""
    return {"win": "W", "loss": "L"}.get(value, "")


def build_replay_filename(entry: dict[str, Any], toon: str) -> str:
    """Build `{YYYYMMDD_HHMMSS}_{matchup}_{result}_{map}_{short_guid}.rep` (time in UTC).

    - `matchup`: `Tracked(P)_vs_Opponent(T)` for a 1v1 where `toon` is found in
      `entry["players"]` (races are omitted when unknown); otherwise just
      `toon`, with the tracked player's `(race)` when known.
    - `result`: `W` for "win", `L` for "loss", omitted otherwise.
    - `map`: the sanitized map name, omitted when empty.
    - `short_guid`: first 8 alphanumerics of the match ID (without `MM-`), a
      hash of the URL when there is no match ID, else `noid`.
    - A missing or invalid (e.g. `0xFFFFFFFF`) `create_time` becomes `unknown`.

    All components are sanitized for Windows and the name is at most
    MAX_FILENAME_LENGTH characters; the map and player names are shortened
    first, so the `.rep` extension and the short GUID are always kept.
    """
    stamp = _format_create_time(entry.get("create_time"))
    result = _result_letter(entry.get("result"))
    map_name = entry.get("map")
    map_part = _sanitize_component(map_name, MAX_MAP_LENGTH) if isinstance(map_name, str) else ""
    guid = _short_match_id(entry.get("match_id"), entry.get("url"))
    players = [list(label) for label in _matchup_parts(entry, toon)]

    def assemble() -> str:
        matchup = "_vs_".join(name + race for name, race in players)
        parts = [stamp, matchup, result, map_part, guid]
        return "_".join(p for p in parts if p) + ".rep"

    name = assemble()
    while len(name) > MAX_FILENAME_LENGTH:
        shrinkable = [(len(map_part), 0, None)] + [
            (len(p[0]), 1, p) for p in players
        ]
        length, _, target = max(shrinkable, key=lambda t: (t[0], -t[1]))
        if length <= 1:
            break
        if target is None:
            map_part = map_part[:-1].strip()
        else:
            target[0] = target[0][:-1].strip() or "_"
        name = assemble()
    return name


def download_replay(
    url: str,
    dest: Path,
    expected_md5: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Path:
    """Download `url` to `dest` atomically and return `dest`.

    Bytes are written to a temporary `.part` file in the same directory and
    moved into place with `os.replace` only after the download (and the MD5
    check, when `expected_md5` is a 32-char hex string) succeeds. The `.part`
    file is removed on any failure. Raises DownloadError (Md5MismatchError on
    a checksum mismatch).
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    check_md5 = (
        expected_md5.lower()
        if isinstance(expected_md5, str) and _MD5_RE.fullmatch(expected_md5)
        else None
    )

    fd, part_name = tempfile.mkstemp(
        prefix=dest.name + ".", suffix=".part", dir=str(dest.parent)
    )
    part = Path(part_name)
    try:
        digest = hashlib.md5()
        written = 0
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=timeout) as resp:
            headers = getattr(resp, "headers", None)
            expected_len = headers.get("Content-Length") if headers is not None else None
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                written += len(chunk)
        if isinstance(expected_len, str) and expected_len.isdigit() and int(expected_len) != written:
            raise DownloadError(
                f"다운로드가 중간에 끊겼습니다 ({written}/{expected_len} bytes): {url}"
            )
        if check_md5 is not None and digest.hexdigest() != check_md5:
            raise Md5MismatchError(
                f"MD5 불일치: 기대값 {check_md5}, 실제 {digest.hexdigest()} ({url})"
            )
        os.replace(part, dest)
    except BaseException as exc:
        part.unlink(missing_ok=True)
        if isinstance(exc, DownloadError) or not isinstance(
            exc, (urllib.error.URLError, http.client.HTTPException, OSError)
        ):
            raise
        raise DownloadError(f"다운로드 실패 ({url}): {exc}") from exc
    return dest
