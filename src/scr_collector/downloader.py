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

DEFAULT_TIMEOUT = 30.0
CHUNK_SIZE = 64 * 1024
MAX_COMPONENT_LENGTH = 80
UNKNOWN_TIME = "unknown-time"
UNKNOWN_MAP = "unknown-map"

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
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return UNKNOWN_TIME
    seconds = value / 1000 if value > 1e11 else value  # tolerate milliseconds
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    except (OverflowError, OSError, ValueError):
        return UNKNOWN_TIME


def _short_match_id(match_id: Any) -> str:
    raw = match_id if isinstance(match_id, str) else ""
    raw = re.sub(r"^MM-", "", raw.strip(), flags=re.IGNORECASE)
    short = re.sub(r"[^0-9A-Za-z]", "", raw)[:8]
    return short or "noid"


def build_replay_filename(entry: dict[str, Any], toon: str) -> str:
    """Build `{YYYYMMDD_HHMMSS}_{toon}_{map}_{match_id_short}.rep` (time in UTC).

    A missing/invalid `create_time` becomes `unknown-time`, a missing map
    `unknown-map`, and a missing match ID `noid`.
    """
    stamp = _format_create_time(entry.get("create_time"))
    toon_part = sanitize_filename(toon, 40)
    map_name = entry.get("map")
    map_part = sanitize_filename(map_name, 40) if isinstance(map_name, str) and map_name.strip() else UNKNOWN_MAP
    return f"{stamp}_{toon_part}_{map_part}_{_short_match_id(entry.get('match_id'))}.rep"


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
