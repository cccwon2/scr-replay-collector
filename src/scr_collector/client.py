"""Local port detection and /v1/gateway connectivity check for StarCraft: Remastered."""

from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PROCESS_NAME = "StarCraft.exe"
HOST = "127.0.0.1"
GATEWAY_PATHS = ("/web-api/v1/gateway", "/v1/gateway")
PROBE_TIMEOUT = 2.0
API_TIMEOUT = 10.0
MATCHES_PATHS = (
    "/web-api/v1/matchmaker-gameinfo-by-toon/{toon}/{gateway}/{game_mode}/{season}",
    "/v1/matchmaker-gameinfo-by-toon/{toon}/{gateway}/{game_mode}/{season}",
)
MATCH_INFO_PATHS = (
    "/web-api/v1/matchmaker-gameinfo-playerinfo/{match_id}",
    "/v1/matchmaker-gameinfo-playerinfo/{match_id}",
)


class ScrClientError(Exception):
    """Base error for client failures."""


class ProcessNotFoundError(ScrClientError):
    """StarCraft.exe is not running."""


class PortNotFoundError(ScrClientError):
    """No valid local API port was found."""


class ApiRequestError(ScrClientError):
    """A local API request failed (connection, timeout, HTTP error).

    `status` is the HTTP status code when the failure was an HTTP error.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ApiResponseError(ScrClientError):
    """A local API response could not be parsed."""


class GatewayRequestError(ApiRequestError):
    """The gateway request failed (connection, timeout, HTTP error)."""


class GatewayResponseError(ApiResponseError):
    """The gateway response could not be parsed."""


class PlayerNotFoundError(ApiRequestError):
    """The player (toon) was not found by the match-history endpoint."""


def _run(cmd: list[str], timeout: float = 15.0) -> str:
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScrClientError(f"명령 실행 실패: {cmd[0]} ({exc})") from exc
    return result.stdout or ""


def parse_tasklist_pids(output: str, process_name: str = PROCESS_NAME) -> set[int]:
    """Parse `tasklist /FO CSV /NH` output into the PIDs of `process_name`."""
    pids: set[int] = set()
    for line in output.splitlines():
        parts = [p.strip().strip('"') for p in line.strip().split('","')]
        if len(parts) < 2:
            continue
        if parts[0].lower() == process_name.lower() and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


_NETSTAT_RE = re.compile(
    r"^\s*TCP\s+(?P<addr>\S+):(?P<port>\d+)\s+\S+\s+LISTENING\s+(?P<pid>\d+)\s*$",
    re.IGNORECASE,
)


def parse_netstat_ports(output: str, pids: set[int], host: str = HOST) -> list[int]:
    """Parse `netstat -ano` output into sorted LISTENING ports on `host` owned by `pids`."""
    ports: set[int] = set()
    for line in output.splitlines():
        m = _NETSTAT_RE.match(line)
        if not m or m.group("addr") != host:
            continue
        if int(m.group("pid")) in pids:
            ports.add(int(m.group("port")))
    return sorted(ports)


def find_candidate_ports(process_name: str = PROCESS_NAME) -> list[int]:
    """Return listening 127.0.0.1 ports owned by StarCraft.exe (Windows only)."""
    tasklist = _run(
        ["tasklist", "/FI", f"IMAGENAME eq {process_name}", "/FO", "CSV", "/NH"]
    )
    pids = parse_tasklist_pids(tasklist, process_name)
    if not pids:
        raise ProcessNotFoundError(f"{process_name} 프로세스를 찾을 수 없습니다.")
    return parse_netstat_ports(_run(["netstat", "-ano", "-p", "TCP"]), pids)


def parse_gateway_response(body: bytes | str) -> Any:
    """Parse the JSON body of a /v1/gateway response."""
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GatewayResponseError("응답이 UTF-8이 아닙니다.") from exc
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise GatewayResponseError(f"응답이 올바른 JSON이 아닙니다: {exc}") from exc
    if not isinstance(data, (list, dict)):
        raise GatewayResponseError("예상하지 못한 응답 형식입니다.")
    return data


def fetch_gateway(
    port: int, timeout: float = PROBE_TIMEOUT, host: str = HOST
) -> Any:
    """GET the gateway endpoint on `port` and return the parsed JSON."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last_error: ScrClientError | None = None
    for path in GATEWAY_PATHS:
        url = f"http://{host}:{port}{path}"
        try:
            with opener.open(url, timeout=timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            last_error = GatewayRequestError(f"HTTP {exc.code} ({url})")
            continue
        except (urllib.error.URLError, OSError) as exc:
            # Timeout / refused: no point trying the alternate path.
            raise GatewayRequestError(f"연결 실패 또는 시간 초과 ({url}): {exc}") from exc
        return parse_gateway_response(body)
    assert last_error is not None
    raise last_error


def _sort_key(entry: dict[str, Any]) -> tuple[int, int, str]:
    gid = str(entry.get("gateway_id", ""))
    if gid.isdigit():
        return (0, int(gid), gid)
    return (1, 0, gid)


def _gateway_entries(data: Any) -> list[dict[str, Any]]:
    """Normalize a gateway response into a list of entries sorted by gateway ID.

    The live API returns a dict of dicts keyed by gateway ID; the ID is injected
    as `gateway_id` when missing. A list of dicts (or a dict wrapping one) is
    also accepted.
    """
    if isinstance(data, dict):
        for key in ("gateways", "gateway", "data"):
            if isinstance(data.get(key), (list, dict)):
                return _gateway_entries(data[key])
        if data and all(isinstance(v, dict) for v in data.values()):
            entries = []
            for key, value in data.items():
                entry = dict(value)
                entry.setdefault("gateway_id", key)
                entries.append(entry)
            return sorted(entries, key=_sort_key)
        return [data]
    return sorted((e for e in data if isinstance(e, dict)), key=_sort_key)


def summarize_gateway(data: Any) -> str:
    """Build a human-readable summary, e.g. `- Korea (id=30, region=kr): online_users=16596`."""
    entries = _gateway_entries(data)
    lines = [f"게이트웨이 수: {len(entries)}"]
    for entry in entries:
        name = entry.get("name") or entry.get("gateway_name") or entry.get("gateway_id")
        ident = [
            f"{label}={entry[key]}"
            for label, key in (("id", "gateway_id"), ("region", "region"))
            if key in entry
        ]
        header = f"- {name}" + (f" ({', '.join(ident)})" if ident else "")
        skip = {"name", "gateway_name", "gateway_id", "region", "is_official"}
        details = [
            f"{k}={v}"
            for k, v in entry.items()
            if k not in skip and isinstance(v, (str, int, float, bool))
        ]
        lines.append(header + (": " + ", ".join(details) if details else ""))
    return "\n".join(lines)


def detect_port(
    process_name: str = PROCESS_NAME, timeout: float = PROBE_TIMEOUT
) -> tuple[int, Any]:
    """Find the SC:R API port. Returns (port, gateway_data).

    Probes each candidate with /v1/gateway and returns the first valid one.
    """
    ports = find_candidate_ports(process_name)
    if not ports:
        raise PortNotFoundError(
            "StarCraft.exe의 로컬 포트를 찾지 못했습니다. Battle.net 로그인 상태인지 확인하세요."
        )
    for port in ports:
        try:
            return port, fetch_gateway(port, timeout)
        except ScrClientError:
            continue
    raise PortNotFoundError(
        f"후보 포트 {ports} 중 /v1/gateway에 응답하는 포트가 없습니다."
    )


def _decode_json(body: bytes | str) -> Any:
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ApiResponseError("응답이 UTF-8이 아닙니다.") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ApiResponseError(f"응답이 올바른 JSON이 아닙니다: {exc}") from exc


def _get_json(
    port: int, path: str, timeout: float = API_TIMEOUT, host: str = HOST
) -> Any:
    """GET `path` on the local API (proxy bypassed) and return the parsed JSON.

    `path` must already be URL-encoded; use `urllib.parse.quote` for user input.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://{host}:{port}{path}"
    try:
        with opener.open(url, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        raise ApiRequestError(f"HTTP {exc.code} ({url})", status=exc.code) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ApiRequestError(f"연결 실패 또는 시간 초과 ({url}): {exc}") from exc
    return _decode_json(body)


def _get_json_with_fallback(
    port: int, paths: tuple[str, ...], timeout: float, host: str = HOST
) -> Any:
    """Try each path in order; fall through to the next only on HTTP errors."""
    last_error: ApiRequestError | None = None
    for path in paths:
        try:
            return _get_json(port, path, timeout, host)
        except ApiRequestError as exc:
            if exc.status is None:
                raise
            last_error = exc
    assert last_error is not None
    raise last_error


def _quote(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


def fetch_player_matches(
    port: int,
    toon: str,
    gateway: int = 30,
    game_mode: int = 1,
    season: int = 0,
    timeout: float = API_TIMEOUT,
) -> Any:
    """Fetch the raw match list of `toon` (nickname) from the local web API."""
    paths = tuple(
        p.format(
            toon=_quote(toon),
            gateway=_quote(gateway),
            game_mode=_quote(game_mode),
            season=_quote(season),
        )
        for p in MATCHES_PATHS
    )
    try:
        return _get_json_with_fallback(port, paths, timeout)
    except ApiRequestError as exc:
        if exc.status == 404:
            raise PlayerNotFoundError(
                f"플레이어 '{toon}'을(를) 찾을 수 없습니다. ({exc})", status=404
            ) from exc
        raise


def fetch_match_info(port: int, match_id: Any, timeout: float = API_TIMEOUT) -> Any:
    """Fetch the raw match-info (player info) payload for `match_id`."""
    paths = tuple(p.format(match_id=_quote(match_id)) for p in MATCH_INFO_PATHS)
    return _get_json_with_fallback(port, paths, timeout)


MATCH_ID_KEYS = (
    "match_id",
    "matchmaker_game_id",
    "matchmaker_match_id",
    "game_id",
    "matchId",
    "gameId",
    "id",
)
MATCH_LIST_KEYS = (
    "matches",
    "games",
    "game_infos",
    "matchmaker_games",
    "matchmaker_game_infos",
    "replays",
    "data",
)
MAP_KEYS = ("map_name", "mapName", "map", "map_title")
TIME_KEYS = (
    "timestamp",
    "game_time",
    "start_time",
    "started_at",
    "created_at",
    "created",
    "date",
    "time",
    "end_time",
)
RESULT_KEYS = ("result", "outcome", "game_result", "winner", "win")


def _match_id_of(item: Any) -> str | None:
    if isinstance(item, bool):
        return None
    if isinstance(item, (int, str)) and str(item) != "":
        return str(item)
    if isinstance(item, dict):
        for key in MATCH_ID_KEYS:
            value = item.get(key)
            if isinstance(value, (int, str)) and not isinstance(value, bool) and str(value):
                return str(value)
    return None


def _match_items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in MATCH_LIST_KEYS:
        if isinstance(payload.get(key), (list, dict)):
            found = _match_items(payload[key])
            if found:
                return found
    lists = [v for v in payload.values() if isinstance(v, list) and v]
    if lists:
        dict_lists = [v for v in lists if all(isinstance(e, dict) for e in v)]
        return (dict_lists or lists)[0]
    if payload and all(isinstance(v, dict) for v in payload.values()):
        items = []
        for key, value in payload.items():
            entry = dict(value)
            if _match_id_of(entry) is None:
                entry["match_id"] = key
            items.append(entry)
        return items
    return []


def parse_match_list(payload: Any) -> list[dict[str, Any]]:
    """Normalize a match-list payload into `[{"match_id": str, "raw": item}, ...]`.

    Tolerates a bare list, a dict wrapping a list, a dict of dicts keyed by match
    ID, and items that are plain IDs. Items without a usable ID are skipped.
    """
    matches = []
    for item in _match_items(payload):
        match_id = _match_id_of(item)
        if match_id is not None:
            matches.append({"match_id": match_id, "raw": item})
    return matches


def _is_replay_url(value: str) -> bool:
    if not value.lower().startswith(("http://", "https://")):
        return False
    path = urllib.parse.urlsplit(value).path
    return path.lower().endswith(".rep")


def _is_replay_url_key(key: str) -> bool:
    k = key.lower()
    return "replay" in k and any(t in k for t in ("url", "link", "download", "uri"))


def extract_replay_urls(payload: Any) -> list[str]:
    """Recursively collect replay download URLs from a match-info payload.

    A string counts when it is an http(s) URL whose path ends in `.rep`, or when
    it is an http(s) URL stored under a replay-URL-like key (e.g. `replay_url`).
    Order is preserved and duplicates removed.
    """
    urls: list[str] = []

    def add(value: str) -> None:
        if value not in urls:
            urls.append(value)

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, str):
            value = node.strip()
            if value.lower().startswith(("http://", "https://")) and (
                _is_replay_url(value) or _is_replay_url_key(key)
            ):
                add(value)
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for v in node:
                walk(v, key)

    walk(payload)
    return urls


def find_first_value(payload: Any, keys: tuple[str, ...]) -> Any:
    """Breadth-first search for the first scalar value under any of `keys` (in priority order)."""
    for wanted in keys:
        queue = [payload]
        while queue:
            node = queue.pop(0)
            if isinstance(node, dict):
                value = node.get(wanted)
                if isinstance(value, (str, int, float, bool)) and value != "":
                    return value
                queue.extend(v for v in node.values() if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                queue.extend(v for v in node if isinstance(v, (dict, list)))
    return None


def summarize_match(
    match_id: str, info: Any, list_item: Any = None, replay_urls: list[str] | None = None
) -> str:
    """Build a concise Korean one-line summary of a match."""
    if replay_urls is None:
        replay_urls = extract_replay_urls(info)
    parts = [f"매치 {match_id}"]
    for label, keys in (("맵", MAP_KEYS), ("시각", TIME_KEYS), ("결과", RESULT_KEYS)):
        value = find_first_value(info, keys)
        if value is None and list_item is not None:
            value = find_first_value(list_item, keys)
        if value is not None:
            parts.append(f"{label}={value}")
    parts.append(f"리플레이: {replay_urls[0]}" if replay_urls else "(리플레이 URL 없음)")
    return " | ".join(parts)
