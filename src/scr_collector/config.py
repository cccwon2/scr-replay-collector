"""Load tracked players (`targets.json`) for the `watch` command."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

DEFAULT_CONFIG_PATH = Path("targets.json")
DEFAULT_GATEWAY = 30
DEFAULT_LIMIT = 10


class ConfigError(Exception):
    """The targets config is missing, malformed, or has no usable target."""


@dataclass(frozen=True)
class Target:
    toon: str
    gateway: int = DEFAULT_GATEWAY
    limit: int = DEFAULT_LIMIT


def _warn_stderr(message: str) -> None:
    print(f"경고: {message}", file=sys.stderr)


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _parse_target(raw: Any, index: int) -> Target | str:
    """Return a Target, or a Korean reason string when the entry is invalid."""
    where = f"targets[{index}]"
    if not isinstance(raw, dict):
        return f"{where}: 객체({{...}})가 아닙니다."
    toon = raw.get("toon")
    if not isinstance(toon, str) or not toon.strip():
        return f"{where}: 'toon'이 없거나 비어 있습니다."
    gateway = raw.get("gateway", DEFAULT_GATEWAY)
    if not _positive_int(gateway):
        return f"{where} ({toon.strip()}): 'gateway'는 1 이상의 정수여야 합니다. (받은 값: {gateway!r})"
    limit = raw.get("limit", DEFAULT_LIMIT)
    if not _positive_int(limit):
        return f"{where} ({toon.strip()}): 'limit'는 1 이상의 정수여야 합니다. (받은 값: {limit!r})"
    return Target(toon=toon.strip(), gateway=gateway, limit=limit)


def load_targets(
    path: str | Path = DEFAULT_CONFIG_PATH,
    warn: Callable[[str], None] = _warn_stderr,
) -> list[Target]:
    """Read and validate the tracked-player list.

    Invalid or duplicate entries are skipped with a warning via `warn`;
    ConfigError is raised when the file is missing/unreadable, is not valid
    JSON, or no valid target remains.
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError(
            f"설정 파일을 찾을 수 없습니다: {path} "
            "(targets.example.json을 복사해 targets.json을 만드세요.)"
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"설정 파일을 읽지 못했습니다: {path} ({exc})") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"설정 파일이 올바른 JSON이 아닙니다: {path} "
            f"({exc.lineno}행 {exc.colno}열: {exc.msg})"
        ) from exc

    raw_targets = data.get("targets") if isinstance(data, dict) else None
    if not isinstance(raw_targets, list):
        raise ConfigError(f"설정 파일에 'targets' 목록이 없습니다: {path}")

    targets: list[Target] = []
    seen: set[tuple[str, int]] = set()
    for index, raw in enumerate(raw_targets):
        parsed = _parse_target(raw, index)
        if isinstance(parsed, str):
            warn(f"{parsed} 건너뜁니다.")
            continue
        key = (parsed.toon.casefold(), parsed.gateway)
        if key in seen:
            warn(f"targets[{index}]: '{parsed.toon}'(gateway {parsed.gateway})이(가) 중복되어 건너뜁니다.")
            continue
        seen.add(key)
        targets.append(parsed)

    if not targets:
        raise ConfigError(
            f"유효한 추적 대상이 없습니다: {path} "
            "(각 항목에 비어 있지 않은 'toon'이 필요하고, 'gateway'/'limit'는 1 이상의 정수여야 합니다.)"
        )
    return targets
