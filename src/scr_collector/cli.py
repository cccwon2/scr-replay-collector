from __future__ import annotations

import argparse
import json
import sys

from . import client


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
        payload = client.fetch_player_matches(
            port, args.toon, gateway=args.gateway, timeout=args.timeout
        )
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
        print(f"오류: 매치 목록 요청에 실패했습니다. {exc}", file=sys.stderr)
        return 1
    except client.ApiResponseError as exc:
        print(f"오류: 매치 목록 응답을 해석하지 못했습니다. {exc}", file=sys.stderr)
        return 1
    except client.ScrClientError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    matches = client.parse_match_list(payload)[: args.limit]

    if args.raw:
        print("# matchmaker-gameinfo-by-toon")
        print(_dump(payload))
        if not matches:
            return 0
        first = matches[0]["match_id"]
        try:
            info = client.fetch_match_info(port, first, timeout=args.timeout)
        except client.ScrClientError as exc:
            print(f"오류: 매치 {first} 상세 요청에 실패했습니다. {exc}", file=sys.stderr)
            return 1
        print(f"# matchmaker-gameinfo-playerinfo ({first})")
        print(_dump(info))
        return 0

    if not matches:
        print(f"'{args.toon}'의 최근 매치가 없습니다.")
        return 0

    print(f"최근 매치 {len(matches)}건 (toon={args.toon}, gateway={args.gateway})")
    failed = 0
    for match in matches:
        match_id = match["match_id"]
        try:
            info = client.fetch_match_info(port, match_id, timeout=args.timeout)
        except client.ScrClientError as exc:
            failed += 1
            print(f"매치 {match_id} | 상세 조회 실패: {exc}")
            print(f"오류: 매치 {match_id} 상세 요청에 실패했습니다. {exc}", file=sys.stderr)
            continue
        print(client.summarize_match(match_id, info, match["raw"]))
    return 1 if failed else 0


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
        "--raw", action="store_true", help="원본 JSON 출력 (매치 목록 + 첫 매치 상세)"
    )
    matches.set_defaults(func=_cmd_matches)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
