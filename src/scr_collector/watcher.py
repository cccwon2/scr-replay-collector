"""Per-player replay collection shared by `download` and `watch`, plus the watch loop."""

from __future__ import annotations

import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import client, downloader, replay
from .config import Target
from .storage import Storage

NOT_RUNNING_MESSAGE = (
    "StarCraft.exe가 실행 중이지 않습니다. "
    "스타크래프트를 실행하고 Battle.net에 로그인한 뒤 다시 시도하세요."
)


@dataclass
class CollectResult:
    """Outcome of collecting one player's replays."""

    downloaded: int = 0
    duplicates: int = 0
    failed: int = 0
    no_url: int = 0
    skipped_short: int = 0

    def add(self, other: "CollectResult") -> None:
        self.downloaded += other.downloaded
        self.duplicates += other.duplicates
        self.failed += other.failed
        self.no_url += other.no_url
        self.skipped_short += other.skipped_short


@dataclass
class RoundResult(CollectResult):
    """Totals of one watch round; `failed` includes whole-target failures."""

    targets: int = 0
    connection_lost: bool = False


def describe_client_error(exc: client.ScrClientError) -> str:
    """Korean one-line description of a client error (no `오류:` prefix)."""
    if isinstance(exc, client.ProcessNotFoundError):
        return NOT_RUNNING_MESSAGE
    if isinstance(exc, client.PlayerNotFoundError):
        return str(exc)
    if isinstance(exc, client.ApiRequestError):
        return f"프로필 요청에 실패했습니다. {exc}"
    if isinstance(exc, client.ApiResponseError):
        return f"프로필 응답을 해석하지 못했습니다. {exc}"
    return str(exc)


def collect_for_target(
    port: int,
    storage: Storage,
    toon: str,
    gateway: int,
    limit: int,
    out_dir: str | Path,
    timeout: float,
    min_duration: float = 0.0,
) -> CollectResult:
    """Download the not-yet-seen recent replays of one player.

    Files go to `<out_dir>/<sanitized toon>/`. Raises `client.ScrClientError`
    when the profile cannot be fetched or parsed; individual replay failures
    are counted in `failed` (and printed to stderr) without aborting. With
    `min_duration` > 0, replays whose header duration is shorter are deleted
    and recorded in SQLite without a file path (so they are not fetched again);
    replays whose duration cannot be read are kept.
    """
    profile = client.fetch_aurora_profile(port, toon, gateway=gateway, timeout=timeout)
    replays = client.parse_profile_replays(profile, toon)[:limit]

    player_dir = Path(out_dir) / downloader.sanitize_filename(toon)
    result = CollectResult()
    for entry in replays:
        url = entry["url"]
        key = entry["match_id"] or url
        if not key:
            result.no_url += 1
            print("건너뜀: 리플레이 URL이 없습니다.", file=sys.stderr)
            continue
        if storage.has_match(key):
            result.duplicates += 1
            continue
        if not url or entry["create_time"] is None:
            try:
                client.fill_missing_replay_url(port, entry, timeout)
            except client.ScrClientError as exc:
                print(f"경고: 매치 {key}의 리플레이 정보 조회 실패: {exc}", file=sys.stderr)
            url = entry["url"]
        if not url:
            result.no_url += 1
            print(f"건너뜀: 리플레이 URL이 없습니다. (매치 {key})", file=sys.stderr)
            continue
        dest = player_dir / downloader.build_replay_filename(entry, toon)
        try:
            downloader.download_replay(
                url, dest, expected_md5=entry["md5"], timeout=timeout
            )
            duration = replay.read_replay_duration(dest) if min_duration > 0 else None
            if duration is not None and duration < min_duration:
                dest.unlink(missing_ok=True)
                storage.record_download(
                    key,
                    toon=toon,
                    gateway=gateway,
                    map=entry["map"],
                    result=entry["result"],
                    md5=entry["md5"],
                    url=url,
                    file_path=None,
                    create_time=entry["create_time"],
                )
                result.skipped_short += 1
                minutes, seconds = divmod(int(duration), 60)
                print(f"건너뜀(짧은 경기 {minutes}분 {seconds:02d}초): 매치 {key}")
                continue
            storage.record_download(
                key,
                toon=toon,
                gateway=gateway,
                map=entry["map"],
                result=entry["result"],
                md5=entry["md5"],
                url=url,
                file_path=dest,
                create_time=entry["create_time"],
            )
        except (downloader.DownloadError, OSError, sqlite3.Error) as exc:
            result.failed += 1
            print(f"실패: 매치 {key}: {exc}", file=sys.stderr)
            continue
        result.downloaded += 1
        print(f"저장: {dest}")
    return result


def run_round(
    port: int,
    storage: Storage,
    targets: list[Target],
    out_dir: str | Path,
    timeout: float,
    delay: float = 1.0,
    min_duration: float = 0.0,
) -> RoundResult:
    """Collect every target once, isolating per-target failures.

    A failing target is reported on stderr and counted as one failure; the
    rest still run. `connection_lost` is set when a request failed without an
    HTTP status (refused/timeout), which usually means the port is stale.
    """
    round_result = RoundResult(targets=len(targets))
    for index, target in enumerate(targets):
        if index > 0 and delay > 0:
            time.sleep(delay)
        try:
            outcome = collect_for_target(
                port,
                storage,
                target.toon,
                target.gateway,
                target.limit,
                out_dir,
                timeout,
                min_duration,
            )
        except client.ScrClientError as exc:
            round_result.failed += 1
            print(f"실패: {target.toon}: {describe_client_error(exc)}", file=sys.stderr)
            if isinstance(exc, client.ApiRequestError) and exc.status is None:
                round_result.connection_lost = True
            continue
        round_result.add(outcome)
    return round_result


def format_round_summary(result: RoundResult, now: datetime | None = None) -> str:
    stamp = (now or datetime.now()).strftime("%H:%M:%S")
    summary = (
        f"[{stamp}] 라운드 완료: 대상 {result.targets}명, "
        f"신규 다운로드 {result.downloaded}건, 중복 {result.duplicates}건, 실패 {result.failed}건"
    )
    if result.skipped_short:
        summary += f", 짧은 경기 건너뜀 {result.skipped_short}건"
    return summary


def watch(
    targets: list[Target],
    storage: Storage,
    out_dir: str | Path,
    timeout: float,
    delay: float,
    interval: float,
    port: int | None = None,
    once: bool = False,
    min_duration: float = 0.0,
) -> int:
    """Run one round (`once`) or poll forever. Returns the process exit code.

    With a fixed `port` it is used as is. Otherwise the port is detected
    lazily and re-detected after a failed detection or a lost connection, so
    a StarCraft.exe restart (new port) is picked up on the next round.
    """
    current_port = port
    try:
        while True:
            if current_port is None:
                try:
                    current_port, _ = client.detect_port(timeout=client.PROBE_TIMEOUT)
                except client.ProcessNotFoundError:
                    if once:
                        print(f"오류: {NOT_RUNNING_MESSAGE}", file=sys.stderr)
                        return 1
                    print(
                        f"경고: {NOT_RUNNING_MESSAGE} {interval:g}초 후 포트를 다시 찾습니다.",
                        file=sys.stderr,
                    )
                except client.ScrClientError as exc:
                    if once:
                        print(f"오류: {exc}", file=sys.stderr)
                        return 1
                    print(
                        f"경고: 포트를 찾지 못했습니다. {exc} {interval:g}초 후 다시 찾습니다.",
                        file=sys.stderr,
                    )

            if current_port is not None:
                result = run_round(
                    current_port, storage, targets, out_dir, timeout, delay, min_duration
                )
                print(format_round_summary(result))
                if once:
                    return 1 if result.failed else 0
                if result.connection_lost and port is None:
                    print(
                        "경고: 로컬 API 연결에 실패했습니다. "
                        "StarCraft.exe가 재시작되었을 수 있어 다음 라운드에 포트를 다시 찾습니다.",
                        file=sys.stderr,
                    )
                    current_port = None

            time.sleep(interval)
    except KeyboardInterrupt:
        print("추적을 종료합니다.")
        return 0
