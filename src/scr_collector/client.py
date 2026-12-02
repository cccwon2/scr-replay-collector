"""Local port detection and /v1/gateway connectivity check for StarCraft: Remastered."""

from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.request
from typing import Any

PROCESS_NAME = "StarCraft.exe"
HOST = "127.0.0.1"
GATEWAY_PATHS = ("/v1/gateway", "/web-api/v1/gateway")
PROBE_TIMEOUT = 2.0


class ScrClientError(Exception):
    """Base error for client failures."""


class ProcessNotFoundError(ScrClientError):
    """StarCraft.exe is not running."""


class PortNotFoundError(ScrClientError):
    """No valid local API port was found."""


class GatewayRequestError(ScrClientError):
    """The gateway request failed (connection, timeout, HTTP error)."""


class GatewayResponseError(ScrClientError):
    """The gateway response could not be parsed."""


def _run(cmd: list[str], timeout: float = 15.0) -> str:
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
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
    last_error: ScrClientError | None = None
    for path in GATEWAY_PATHS:
        url = f"http://{host}:{port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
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


def _gateway_entries(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        for key in ("gateways", "gateway", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            return [data]
    return [e for e in data if isinstance(e, dict)]


def summarize_gateway(data: Any) -> str:
    """Build a human-readable summary of a gateway response."""
    entries = _gateway_entries(data)
    lines = [f"게이트웨이 수: {len(entries)}"]
    for entry in entries:
        name = entry.get("name") or entry.get("gateway_name") or entry.get("gateway_id")
        details = []
        for key, value in entry.items():
            if key in ("name", "gateway_name"):
                continue
            if isinstance(value, (str, int, float, bool)):
                details.append(f"{key}={value}")
        lines.append(f"- {name}: " + ", ".join(details) if details else f"- {name}")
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
