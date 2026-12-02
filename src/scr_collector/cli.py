from __future__ import annotations

import argparse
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scr_collector")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="로컬 SC:R 웹 API 연결 확인")
    check.add_argument("--port", type=int, help="포트를 직접 지정 (자동 감지 생략)")
    check.add_argument(
        "--timeout", type=float, default=client.PROBE_TIMEOUT, help="요청 타임아웃(초)"
    )
    check.set_defaults(func=_cmd_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
