from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from . import client, config, downloader, watcher
from .storage import DEFAULT_DB_PATH, Storage


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        if args.port is not None:
            port = args.port
            data = client.fetch_gateway(port, args.timeout)
        else:
            port, data = client.detect_port(timeout=args.timeout)
    except client.ProcessNotFoundError:
        print(
            "오류: StarCraft.exe가 실행 중이지 않습니다. "
            "스타크래프트를 실행하고 Battle.net에 로그인한 뒤 다시 시도하세요.",
            file=sys.stderr,
        )
        return 1
    except client.PortNotFoundError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    except client.GatewayRequestError as exc:
        print(f"오류: 포트 {args.port}에서 응답을 받지 못했습니다. {exc}", file=sys.stderr)
        return 1
    except client.GatewayResponseError as exc:
        print(f"오류: /v1/gateway 응답을 해석하지 못했습니다. {exc}", file=sys.stderr)
        return 1
    except client.ScrClientError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    print(f"감지된 포트: {port}")
    print(client.summarize_gateway(data))
    return 0


def _dump(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _cmd_matches(args: argparse.Namespace) -> int:
    if args.limit < 1:
        print("오류: --limit은 1 이상이어야 합니다.", file=sys.stderr)
        return 1
    try:
        port = args.port
        if port is None:
            port, _ = client.detect_port(timeout=client.PROBE_TIMEOUT)
        profile = client.fetch_aurora_profile(
            port, args.toon, gateway=args.gateway, timeout=args.timeout
        )
        if args.raw:
            print(_dump(profile))
            return 0
        replays = client.parse_profile_replays(profile, args.toon)[: args.limit]
    except client.ProcessNotFoundError:
        print(
            "오류: StarCraft.exe가 실행 중이지 않습니다. "
            "스타크래프트를 실행하고 Battle.net에 로그인한 뒤 다시 시도하세요.",
            file=sys.stderr,
        )
        return 1
    except client.PlayerNotFoundError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    except client.ApiRequestError as exc:
        print(f"오류: 프로필 요청에 실패했습니다. {exc}", file=sys.stderr)
        return 1
    except client.ApiResponseError as exc:
        print(f"오류: 프로필 응답을 해석하지 못했습니다. {exc}", file=sys.stderr)
        return 1
    except client.ScrClientError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    if not replays:
        print(f"'{args.toon}'의 최근 리플레이가 없습니다.")
        return 0
    print(f"최근 매치 {len(replays)}건 (toon={args.toon}, gateway={args.gateway})")
    for entry in replays:
        try:
            client.fill_missing_replay_url(port, entry, args.timeout)
        except client.ScrClientError as exc:
            print(f"경고: 매치 {entry['match_id']}의 리플레이 URL 조회 실패: {exc}", file=sys.stderr)
        print(client.summarize_replay(entry))
    return 0


def _cmd_download(args: argparse.Namespace) -> int:
    if args.limit < 1:
        print("오류: --limit은 1 이상이어야 합니다.", file=sys.stderr)
        return 1
    if not args.min_duration >= 0:
        print("오류: --min-duration은 0 이상이어야 합니다.", file=sys.stderr)
        return 1
    try:
        port = args.port
        if port is None:
            port, _ = client.detect_port(timeout=client.PROBE_TIMEOUT)
        with Storage(args.db) as storage:
            result = watcher.collect_for_target(
                port,
                storage,
                args.toon,
                args.gateway,
                args.limit,
                args.out,
                args.timeout,
                args.min_duration,
            )
    except client.ScrClientError as exc:
        print(f"오류: {watcher.describe_client_error(exc)}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(f"오류: 상태 DB({args.db})를 열지 못했습니다. {exc}", file=sys.stderr)
        return 1

    if result.no_url:
        print(f"리플레이 URL 없음 {result.no_url}건은 건너뛰었습니다.")
    summary = (
        f"완료: 다운로드 {result.downloaded}건, 중복 건너뜀 {result.duplicates}건, "
        f"실패 {result.failed}건"
    )
    if result.skipped_short:
        summary += f", 짧은 경기 건너뜀 {result.skipped_short}건"
    print(summary)
    return 1 if result.failed else 0


def _cmd_watch(args: argparse.Namespace) -> int:
    if args.interval <= 0:
        print("오류: --interval은 0보다 커야 합니다.", file=sys.stderr)
        return 1
    if args.delay < 0:
        print("오류: --delay는 0 이상이어야 합니다.", file=sys.stderr)
        return 1
    if not args.min_duration >= 0:
        print("오류: --min-duration은 0 이상이어야 합니다.", file=sys.stderr)
        return 1
    try:
        targets = config.load_targets(args.config)
    except config.ConfigError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    names = ", ".join(t.toon for t in targets)
    print(f"추적 대상 {len(targets)}명: {names}")
    try:
        with Storage(args.db) as storage:
            return watcher.watch(
                targets,
                storage,
                args.out,
                args.timeout,
                args.delay,
                args.interval,
                port=args.port,
                once=args.once,
                min_duration=args.min_duration,
            )
    except sqlite3.Error as exc:
        print(f"오류: 상태 DB({args.db})를 열지 못했습니다. {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scr_collector")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="로컬 SC:R 웹 API 연결 확인")
    check.add_argument("--port", type=int, help="포트를 직접 지정 (자동 감지 생략)")
    check.add_argument(
        "--timeout", type=float, default=client.PROBE_TIMEOUT, help="요청 타임아웃(초)"
    )
    check.set_defaults(func=_cmd_check)

    matches = sub.add_parser("matches", help="한 플레이어의 최근 1v1 래더 매치와 리플레이 URL 조회")
    matches.add_argument("--toon", required=True, help="플레이어 닉네임")
    matches.add_argument("--gateway", type=int, default=30, help="게이트웨이 ID (기본 30=Korea)")
    matches.add_argument("--limit", type=int, default=5, help="조회할 최근 매치 수 (기본 5)")
    matches.add_argument("--port", type=int, help="포트를 직접 지정 (자동 감지 생략)")
    matches.add_argument(
        "--timeout", type=float, default=client.API_TIMEOUT, help="요청 타임아웃(초)"
    )
    matches.add_argument(
        "--raw", action="store_true", help="aurora-profile 원본 JSON 출력 (실제 스키마 확인용)"
    )
    matches.set_defaults(func=_cmd_matches)

    download = sub.add_parser(
        "download", help="한 플레이어의 최근 리플레이를 .rep 파일로 저장 (SQLite로 중복 방지)"
    )
    download.add_argument("--toon", required=True, help="플레이어 닉네임")
    download.add_argument("--gateway", type=int, default=30, help="게이트웨이 ID (기본 30=Korea)")
    download.add_argument("--limit", type=int, default=10, help="처리할 최근 매치 수 (기본 10)")
    download.add_argument("--out", default="./replays", help="저장 폴더 (기본 ./replays)")
    download.add_argument(
        "--db", default=str(DEFAULT_DB_PATH), help="SQLite 상태 DB 경로 (기본 ./data/state.db)"
    )
    download.add_argument("--port", type=int, help="포트를 직접 지정 (자동 감지 생략)")
    download.add_argument(
        "--timeout", type=float, default=downloader.DEFAULT_TIMEOUT, help="요청 타임아웃(초, 기본 30)"
    )
    download.add_argument(
        "--min-duration",
        type=float,
        default=0.0,
        help="이 길이(초)보다 짧은 경기는 저장하지 않음 (기본 0=사용 안 함, 예: 180=3분)",
    )
    download.set_defaults(func=_cmd_download)

    watch = sub.add_parser(
        "watch", help="targets.json의 여러 플레이어를 주기적으로 추적해 새 리플레이 다운로드"
    )
    watch.add_argument(
        "--config", default=str(config.DEFAULT_CONFIG_PATH), help="추적 대상 JSON (기본 targets.json)"
    )
    watch.add_argument("--interval", type=float, default=300.0, help="라운드 간격(초, 기본 300)")
    watch.add_argument("--delay", type=float, default=1.0, help="대상 사이 대기(초, 기본 1.0)")
    watch.add_argument("--once", action="store_true", help="한 라운드만 실행하고 종료")
    watch.add_argument("--out", default="./replays", help="저장 폴더 (기본 ./replays)")
    watch.add_argument(
        "--db", default=str(DEFAULT_DB_PATH), help="SQLite 상태 DB 경로 (기본 ./data/state.db)"
    )
    watch.add_argument("--port", type=int, help="포트를 직접 지정 (자동 감지 생략)")
    watch.add_argument(
        "--timeout", type=float, default=downloader.DEFAULT_TIMEOUT, help="요청 타임아웃(초, 기본 30)"
    )
    watch.add_argument(
        "--min-duration",
        type=float,
        default=0.0,
        help="이 길이(초)보다 짧은 경기는 저장하지 않음 (기본 0=사용 안 함, 예: 180=3분)",
    )
    watch.set_defaults(func=_cmd_watch)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
