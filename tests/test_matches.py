import contextlib
import io
import json
import os
import socket
import sys
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from scr_collector import cli, client  # noqa: E402

BASE = "http://127.0.0.1:50123"
REP_URL = "https://example.com/replays/abc123.rep"

MATCH_LIST = {
    "matches": [
        {"match_id": 111, "map_name": "Fighting Spirit", "result": "win"},
        {"match_id": 222, "map_name": "Circuit Breaker"},
        {"match_id": 333},
    ]
}
INFO_WITH_REPLAY = {
    "map": "Fighting Spirit",
    "timestamp": "2026-01-02T03:04:05Z",
    "players": [{"toon": "x", "result": "win"}],
    "replay": {"download": {"url": REP_URL}},
}
INFO_WITHOUT_REPLAY = {"map": "Circuit Breaker", "players": []}


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def j(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


class FakeApi:
    """Routes opener.open(url) calls to canned responses keyed by URL."""

    def __init__(self, routes):
        self.routes = routes
        self.urls = []
        self.opener = mock.Mock()
        self.opener.open = mock.Mock(side_effect=self._open)

    def _open(self, url, timeout=None):
        self.urls.append(url)
        result = self.routes.get(url)
        if result is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if isinstance(result, BaseException):
            raise result
        return FakeResponse(result)

    def patch(self):
        return mock.patch("urllib.request.build_opener", return_value=self.opener)


class ExtractReplayUrlsTests(unittest.TestCase):
    def test_found_in_nested_structure(self):
        self.assertEqual(client.extract_replay_urls(INFO_WITH_REPLAY), [REP_URL])

    def test_found_with_query_string_and_uppercase_extension(self):
        url = "http://cdn.example.com/a/B.REP?token=1"
        self.assertEqual(client.extract_replay_urls([{"x": [url]}]), [url])

    def test_found_under_replay_url_like_key(self):
        url = "https://example.com/download/42"
        payload = {"game": {"replay_url": url, "other_url": "https://example.com/x"}}
        self.assertEqual(client.extract_replay_urls(payload), [url])

    def test_dedup_and_order(self):
        a, b = "https://e.com/a.rep", "https://e.com/b.rep"
        self.assertEqual(client.extract_replay_urls({"p": [a, b, a]}), [a, b])

    def test_missing(self):
        self.assertEqual(client.extract_replay_urls(INFO_WITHOUT_REPLAY), [])
        self.assertEqual(client.extract_replay_urls(None), [])
        self.assertEqual(client.extract_replay_urls("https://e.com/page.html"), [])

    def test_non_http_rep_ignored(self):
        self.assertEqual(client.extract_replay_urls({"f": "C:/replays/a.rep"}), [])
        self.assertEqual(client.extract_replay_urls({"f": "a.rep"}), [])


class ParseMatchListTests(unittest.TestCase):
    def ids(self, payload):
        return [m["match_id"] for m in client.parse_match_list(payload)]

    def test_wrapped_list(self):
        self.assertEqual(self.ids(MATCH_LIST), ["111", "222", "333"])

    def test_bare_list_and_plain_ids(self):
        self.assertEqual(self.ids([{"id": 1}, {"game_id": "2"}, 3, "4"]), ["1", "2", "3", "4"])

    def test_unknown_wrapper_key(self):
        self.assertEqual(self.ids({"foo": [{"match_id": 7}]}), ["7"])

    def test_dict_of_dicts_keyed_by_id(self):
        self.assertEqual(self.ids({"9": {"map": "A"}, "8": {"map": "B"}}), ["9", "8"])

    def test_skips_items_without_id_and_empty(self):
        self.assertEqual(self.ids([{"map": "A"}, {"match_id": 5}]), ["5"])
        self.assertEqual(self.ids({}), [])
        self.assertEqual(self.ids([]), [])
        self.assertEqual(self.ids(None), [])


class FetchTests(unittest.TestCase):
    def test_nickname_is_url_encoded(self):
        nick = "한글 닉/네임?#"
        api = FakeApi({})
        with api.patch(), self.assertRaises(client.PlayerNotFoundError):
            client.fetch_player_matches(50123, nick)
        encoded = (
            "%ED%95%9C%EA%B8%80%20%EB%8B%89%2F%EB%84%A4%EC%9E%84%3F%23"
        )
        self.assertEqual(
            api.urls[0], f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/{encoded}/30/1/0"
        )

    def test_match_list_url_and_params(self):
        url = f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/10/2/5"
        api = FakeApi({url: j(MATCH_LIST)})
        with api.patch() as build_opener:
            data = client.fetch_player_matches(
                50123, "bob", gateway=10, game_mode=2, season=5, timeout=3.0
            )
        self.assertEqual(data, MATCH_LIST)
        self.assertEqual(api.urls, [url])
        self.assertEqual(api.opener.open.call_args[1]["timeout"], 3.0)
        (handler,) = build_opener.call_args[0]
        self.assertIsInstance(handler, urllib.request.ProxyHandler)
        self.assertEqual(handler.proxies, {})

    def test_match_list_falls_back_to_legacy_path(self):
        url = f"{BASE}/v1/matchmaker-gameinfo-by-toon/bob/30/1/0"
        api = FakeApi({url: j(MATCH_LIST)})
        with api.patch():
            client.fetch_player_matches(50123, "bob")
        self.assertEqual(
            api.urls,
            [f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/30/1/0", url],
        )

    def test_player_not_found_on_404(self):
        with FakeApi({}).patch():
            with self.assertRaises(client.PlayerNotFoundError) as ctx:
                client.fetch_player_matches(50123, "ghost")
        self.assertIn("ghost", str(ctx.exception))

    def test_server_error_is_request_error_not_not_found(self):
        err = urllib.error.HTTPError("u", 500, "boom", {}, None)
        api = FakeApi(
            {
                f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/30/1/0": err,
                f"{BASE}/v1/matchmaker-gameinfo-by-toon/bob/30/1/0": err,
            }
        )
        with api.patch(), self.assertRaises(client.ApiRequestError) as ctx:
            client.fetch_player_matches(50123, "bob")
        self.assertNotIsInstance(ctx.exception, client.PlayerNotFoundError)
        self.assertEqual(ctx.exception.status, 500)

    def test_timeout_does_not_fall_back(self):
        api = FakeApi(
            {f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/30/1/0": socket.timeout("t")}
        )
        with api.patch(), self.assertRaises(client.ApiRequestError):
            client.fetch_player_matches(50123, "bob")
        self.assertEqual(len(api.urls), 1)

    def test_invalid_json_is_response_error(self):
        api = FakeApi({f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/30/1/0": b"nope"})
        with api.patch(), self.assertRaises(client.ApiResponseError):
            client.fetch_player_matches(50123, "bob")

    def test_non_utf8_is_response_error(self):
        api = FakeApi({f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/30/1/0": b"\xff\xfe"})
        with api.patch(), self.assertRaises(client.ApiResponseError):
            client.fetch_player_matches(50123, "bob")

    def test_fetch_match_info_and_fallback(self):
        url = f"{BASE}/v1/matchmaker-gameinfo-playerinfo/111"
        api = FakeApi({url: j(INFO_WITH_REPLAY)})
        with api.patch():
            data = client.fetch_match_info(50123, 111)
        self.assertEqual(data, INFO_WITH_REPLAY)
        self.assertEqual(
            api.urls, [f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/111", url]
        )

    def test_gateway_errors_are_api_errors(self):
        self.assertTrue(issubclass(client.GatewayRequestError, client.ApiRequestError))
        self.assertTrue(issubclass(client.GatewayResponseError, client.ApiResponseError))


class SummarizeMatchTests(unittest.TestCase):
    def test_with_replay(self):
        line = client.summarize_match("111", INFO_WITH_REPLAY)
        self.assertIn("매치 111", line)
        self.assertIn("맵=Fighting Spirit", line)
        self.assertIn("시각=2026-01-02T03:04:05Z", line)
        self.assertIn("결과=win", line)
        self.assertIn(REP_URL, line)

    def test_missing_replay_uses_list_item_fields(self):
        line = client.summarize_match("222", INFO_WITHOUT_REPLAY, {"result": "loss"})
        self.assertIn("결과=loss", line)
        self.assertIn("(리플레이 URL 없음)", line)

    def test_bare_minimum(self):
        self.assertEqual(
            client.summarize_match("1", {}), "매치 1 | (리플레이 URL 없음)"
        )


class MatchesCliTests(unittest.TestCase):
    LIST_URL = f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/30/1/0"

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def routes(self, **extra):
        routes = {
            self.LIST_URL: j(MATCH_LIST),
            f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/111": j(INFO_WITH_REPLAY),
            f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/222": j(INFO_WITHOUT_REPLAY),
            f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/333": j({}),
        }
        routes.update(extra)
        return routes

    def test_default_summary_lines(self):
        api = FakeApi(self.routes())
        with api.patch():
            code, out, err = self.run_cli(["matches", "--toon", "bob", "--port", "50123"])
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertIn(f"매치 111 | 맵=Fighting Spirit | 시각=2026-01-02T03:04:05Z | 결과=win | 리플레이: {REP_URL}", out)
        self.assertIn("매치 222 | 맵=Circuit Breaker | (리플레이 URL 없음)", out)
        self.assertIn("매치 333 | (리플레이 URL 없음)", out)

    def test_limit(self):
        api = FakeApi(self.routes())
        with api.patch():
            code, out, _ = self.run_cli(
                ["matches", "--toon", "bob", "--port", "50123", "--limit", "1"]
            )
        self.assertEqual(code, 0)
        self.assertIn("매치 111", out)
        self.assertNotIn("매치 222", out)
        info_urls = [u for u in api.urls if "playerinfo" in u]
        self.assertEqual(info_urls, [f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/111"])

    def test_gateway_option_default_and_override(self):
        url = f"{BASE}/web-api/v1/matchmaker-gameinfo-by-toon/bob/45/1/0"
        api = FakeApi({url: j({"matches": []})})
        with api.patch():
            code, out, _ = self.run_cli(
                ["matches", "--toon", "bob", "--port", "50123", "--gateway", "45"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(api.urls, [url])
        self.assertIn("최근 매치가 없습니다", out)

    def test_raw_prints_list_and_first_info_only(self):
        api = FakeApi(self.routes())
        with api.patch():
            code, out, _ = self.run_cli(["matches", "--toon", "bob", "--port", "50123", "--raw"])
        self.assertEqual(code, 0)
        self.assertIn("# matchmaker-gameinfo-by-toon", out)
        self.assertIn("# matchmaker-gameinfo-playerinfo (111)", out)
        self.assertIn('"match_id": 333', out)
        self.assertIn(REP_URL, out)
        self.assertNotIn("매치 111 |", out)
        info_urls = [u for u in api.urls if "playerinfo" in u]
        self.assertEqual(len(info_urls), 1)

    def test_raw_with_no_matches_prints_only_list(self):
        api = FakeApi({self.LIST_URL: j({"matches": []})})
        with api.patch():
            code, out, _ = self.run_cli(["matches", "--toon", "bob", "--port", "50123", "--raw"])
        self.assertEqual(code, 0)
        self.assertIn("# matchmaker-gameinfo-by-toon", out)
        self.assertNotIn("playerinfo", out)

    def test_autodetects_port(self):
        api = FakeApi(self.routes())
        with api.patch(), mock.patch.object(client, "detect_port", return_value=(50123, [])) as dp:
            code, _, _ = self.run_cli(["matches", "--toon", "bob"])
        self.assertEqual(code, 0)
        dp.assert_called_once()

    def test_player_not_found_exits_1(self):
        with FakeApi({}).patch():
            code, out, err = self.run_cli(["matches", "--toon", "ghost", "--port", "50123"])
        self.assertEqual(code, 1)
        self.assertIn("오류", err)
        self.assertIn("ghost", err)
        self.assertEqual(out, "")

    def test_request_failure_exits_1(self):
        api = FakeApi({self.LIST_URL: socket.timeout("t")})
        with api.patch():
            code, out, err = self.run_cli(["matches", "--toon", "bob", "--port", "50123"])
        self.assertEqual(code, 1)
        self.assertIn("오류", err)
        self.assertEqual(out, "")

    def test_bad_response_exits_1(self):
        with FakeApi({self.LIST_URL: b"<html>"}).patch():
            code, _, err = self.run_cli(["matches", "--toon", "bob", "--port", "50123"])
        self.assertEqual(code, 1)
        self.assertIn("해석", err)

    def test_no_process_exits_1(self):
        with mock.patch.object(client, "detect_port", side_effect=client.ProcessNotFoundError("x")):
            code, _, err = self.run_cli(["matches", "--toon", "bob"])
        self.assertEqual(code, 1)
        self.assertIn("StarCraft.exe", err)

    def test_invalid_limit_exits_1(self):
        code, _, err = self.run_cli(["matches", "--toon", "bob", "--port", "1", "--limit", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--limit", err)

    def test_detail_failure_reported_and_exit_1(self):
        bad = f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/222"
        api = FakeApi(self.routes(**{bad: socket.timeout("t")}))
        with api.patch():
            code, out, err = self.run_cli(["matches", "--toon", "bob", "--port", "50123"])
        self.assertEqual(code, 1)
        self.assertIn("매치 111", out)
        self.assertIn("매치 222 | 상세 조회 실패", out)
        self.assertIn("매치 333", out)
        self.assertIn("오류", err)

    def test_toon_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["matches"])


if __name__ == "__main__":
    unittest.main()
