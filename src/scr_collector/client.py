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
REPLAY_EXTENSIONS = (".replay", ".rep")
AURORA_PROFILE_PATH = "/web-api/v2/aurora-profile-by-toon/{toon}/{gateway}"
MATCH_INFO_PATH = "/web-api/v1/matchmaker-gameinfo-playerinfo/{match_id}"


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


def _quote(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


def fetch_aurora_profile(
    port: int,
    toon: str,
    gateway: int = 30,
    request_flags: str = "scr_profile",
    timeout: float = API_TIMEOUT,
) -> Any:
    """Fetch the aurora profile of `toon` (nickname): `game_results` and `replays`.

    Raises PlayerNotFoundError on HTTP 404.
    """
    path = AURORA_PROFILE_PATH.format(toon=_quote(toon), gateway=_quote(gateway))
    path += "?" + urllib.parse.urlencode({"request_flags": request_flags})
    try:
        return _get_json(port, path, timeout)
    except ApiRequestError as exc:
        if exc.status == 404:
            raise PlayerNotFoundError(
                f"플레이어 '{toon}'을(를) 찾을 수 없습니다. ({exc})", status=404
            ) from exc
        raise


def fetch_match_info(port: int, match_id: str, timeout: float = API_TIMEOUT) -> Any:
    """Fetch `/v1/matchmaker-gameinfo-playerinfo/{match_id}` (includes `replays[].url`/`md5`).

    Used as a fallback for matches whose aurora-profile replay entry has no URL.
    """
    return _get_json(port, MATCH_INFO_PATH.format(match_id=_quote(match_id)), timeout)


CREATE_TIME_SENTINEL = 0xFFFFFFFF


def valid_create_time(value: Any) -> int | None:
    """Return `value` when it is a plausible Unix `create_time`, else None.

    The API reports unset timestamps as the uint32 sentinel `0xFFFFFFFF`
    (`4294967295`, which would format as `2106-02-07`). None, non-int values,
    bools, `<= 0` and `>= 0xFFFFFFFF` are all treated as unset.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0 or value >= CREATE_TIME_SENTINEL:
        return None
    return value


def _is_http_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("http://", "https://"))


def resolve_replay_from_match_info(info: Any) -> tuple[str | None, str | None]:
    """Pick `(url, md5)` from a match-info payload; `(None, None)` when no URL is found.

    Prefers the first `info["replays"]` item with a valid http(s) `url` (its
    `md5` is returned when it is a string), else falls back to
    `extract_replay_urls(info)` with no MD5.
    """
    if not isinstance(info, dict):
        return None, None
    for replay in _dicts(info.get("replays")):
        url = replay.get("url")
        if _is_http_url(url):
            md5 = replay.get("md5")
            return url.strip(), md5 if isinstance(md5, str) and md5 else None
    found = extract_replay_urls(info)
    return (found[0], None) if found else (None, None)


def resolve_create_time_from_match_info(info: Any, url: str | None = None) -> int | None:
    """Pick a valid `create_time` from `info["replays"]`, or None when there is none.

    The replay whose `url` equals `url` wins; otherwise the first replay with a
    valid timestamp is used. Sentinel/invalid values are skipped.
    """
    if not isinstance(info, dict):
        return None
    replays = _dicts(info.get("replays"))
    if url:
        for replay in replays:
            if isinstance(replay.get("url"), str) and replay["url"].strip() == url:
                found = valid_create_time(replay.get("create_time"))
                if found is not None:
                    return found
    for replay in replays:
        found = valid_create_time(replay.get("create_time"))
        if found is not None:
            return found
    return None


def fill_missing_replay_url(port: int, entry: dict[str, Any], timeout: float = API_TIMEOUT) -> bool:
    """Populate missing `url`/`md5`/`create_time` of `entry` from match info.

    The lookup is only made when `entry["url"]` is empty or
    `entry["create_time"]` is None, and only when there is a `match_id`.
    Fields that are already set are never overwritten. Returns True if the
    entry has a URL afterwards. Raises ScrClientError when the lookup fails.
    """
    needs_url = not entry.get("url")
    needs_time = entry.get("create_time") is None
    if not (needs_url or needs_time):
        return True
    match_id = entry.get("match_id")
    if not match_id:
        return bool(entry.get("url"))
    info = fetch_match_info(port, match_id, timeout)
    if needs_url:
        url, md5 = resolve_replay_from_match_info(info)
        if url:
            entry["url"] = url
            if md5 and not entry.get("md5"):
                entry["md5"] = md5
    if needs_time:
        entry["create_time"] = resolve_create_time_from_match_info(info, entry.get("url"))
    return bool(entry.get("url"))


def _is_replay_url(value: str) -> bool:
    if not value.lower().startswith(("http://", "https://")):
        return False
    return urllib.parse.urlsplit(value).path.lower().endswith(REPLAY_EXTENSIONS)


def _is_replay_url_key(key: str) -> bool:
    k = key.lower()
    return "replay" in k and any(t in k for t in ("url", "link", "download", "uri"))


def extract_replay_urls(payload: Any) -> list[str]:
    """Recursively collect replay download URLs from an arbitrary JSON payload.

    A string counts when it is an http(s) URL whose path ends in `.replay` or
    `.rep`, or an http(s) URL stored under a replay-URL-like key (e.g.
    `replay_url`). Order is preserved and duplicates removed.
    """
    urls: list[str] = []

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, str):
            value = node.strip()
            if value.lower().startswith(("http://", "https://")) and (
                _is_replay_url(value) or _is_replay_url_key(key)
            ):
                if value not in urls:
                    urls.append(value)
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for v in node:
                walk(v, key)

    walk(payload)
    return urls


def clean_text(value: Any) -> str:
    """Strip ASCII control chars (StarCraft color codes such as \x07) and whitespace."""
    return "".join(c for c in str(value) if ord(c) >= 0x20).strip()


def _split_csv(value: Any) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        return []
    return [clean_text(part) for part in value.split(",")]


def _race_of(entry: dict[str, Any]) -> str:
    attrs = entry.get("attributes")
    race = attrs.get("race") if isinstance(attrs, dict) else None
    return clean_text(race) if isinstance(race, str) else ""


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [e for e in value if isinstance(e, dict)] if isinstance(value, list) else []


def _create_time(entry: dict[str, Any]) -> int:
    """Sort key: valid `create_time`, or 0 so unset timestamps sort last."""
    return valid_create_time(entry.get("create_time")) or 0


def parse_profile_replays(profile: Any, toon: str | None = None) -> list[dict[str, Any]]:
    """Turn an aurora profile into replay entries, newest first.

    Each `profile["replays"]` item is joined by `link` to
    `profile["game_results"][].match_guid`. Returned dicts have: `match_id`,
    `url`, `md5`, `create_time` (None when missing or the `0xFFFFFFFF` sentinel), `map`, `players` (list of
    `{"toon", "race", "result"}`) and `result` (the result of `toon`, matched
    case-insensitively, or None when unknown). Players come from `game_results`
    when the match is found there, else from the replay's comma-separated
    `replay_player_names` / `replay_player_races` attributes.
    """
    if not isinstance(profile, dict):
        raise ApiResponseError("예상하지 못한 프로필 응답 형식입니다.")

    results_by_guid = {
        r["match_guid"]: r
        for r in _dicts(profile.get("game_results"))
        if isinstance(r.get("match_guid"), str)
    }
    wanted = clean_text(toon).casefold() if toon else None

    entries = []
    for replay in _dicts(profile.get("replays")):
        attrs = replay.get("attributes")
        attrs = attrs if isinstance(attrs, dict) else {}
        game = results_by_guid.get(replay.get("link"), {})
        game_attrs = game.get("attributes")
        game_attrs = game_attrs if isinstance(game_attrs, dict) else {}

        players = [
            {
                "toon": clean_text(p.get("toon", "")),
                "race": _race_of(p),
                "result": p.get("result") if isinstance(p.get("result"), str) else None,
            }
            for p in _dicts(game.get("players"))
            if clean_text(p.get("toon") or "")
        ]
        if not players:
            names = _split_csv(attrs.get("replay_player_names"))
            races = _split_csv(attrs.get("replay_player_races"))
            players = [
                {
                    "toon": name,
                    "race": races[i] if i < len(races) else "",
                    "result": None,
                }
                for i, name in enumerate(names)
            ]

        result = None
        if wanted is not None:
            for p in players:
                if p["toon"].casefold() == wanted and p["result"]:
                    result = p["result"]
                    break

        url = replay.get("url")
        if not (isinstance(url, str) and url.strip()):
            found = extract_replay_urls(replay)
            url = found[0] if found else None

        map_name = attrs.get("map_title") or game_attrs.get("mapName") or ""
        link = replay.get("link")
        entries.append(
            {
                "match_id": link if isinstance(link, str) else "",
                "url": url,
                "md5": replay.get("md5"),
                "create_time": valid_create_time(replay.get("create_time")),
                "map": clean_text(map_name),
                "players": players,
                "result": result,
            }
        )
    entries.sort(key=lambda e: _create_time(e), reverse=True)
    return entries


def summarize_replay(entry: dict[str, Any]) -> str:
    """Build a concise Korean one-line summary of a parsed replay entry."""
    parts = [f"매치 {entry['match_id'] or '(ID 없음)'}"]
    if entry["map"]:
        parts.append(f"맵={entry['map']}")
    if entry["players"]:
        names = [
            f"{p['toon']}({p['race'][:1].upper()})" if p["race"] else p["toon"]
            for p in entry["players"]
        ]
        parts.append("플레이어=" + " vs ".join(names))
    if entry["result"]:
        parts.append(f"결과={entry['result']}")
    parts.append(f"리플레이: {entry['url']}" if entry["url"] else "(리플레이 URL 없음)")
    return " | ".join(parts)
