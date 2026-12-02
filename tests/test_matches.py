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
GCS = "https://storage.googleapis.com/starcraft-user-uploads-prod/S1-replays"
GUID_NEW = "MM-44DC52CE-EE40-11F1-8309-FA167BDDA520"
GUID_MID = "MM-11111111-EE40-11F1-8309-FA167BDDA520"
GUID_OLD = "MM-22222222-EE40-11F1-8309-FA167BDDA520"
URL_NEW = f"{GCS}/2026/05/abc.replay"
URL_MID = f"{GCS}/2026/05/mid.replay"
URL_OLD = f"{GCS}/2026/04/old.replay"

# Replays are intentionally not in create_time order.
PROFILE = {
    "replays": [
        {
            "link": GUID_OLD,
            "url": URL_OLD,
            "md5": "0" * 32,
            "create_time": 1700000000,
            "attributes": {
                "map_title": "\x07Fighting \x05Spirit",
                "replay_player_names": "oooweiwei,Rival",
                "replay_player_races": "Terran,Protoss",
                "replay_result": "1",
            },
        },
        {
            "link": GUID_NEW,
            "url": URL_NEW,
            "md5": "a" * 32,
            "create_time": 1780000000,
            "attributes": {
                "map_title": "\x07Backrooms \x051.1",
                "replay_player_names": "oooweiwei,PlutoV2.0",
                "replay_player_races": "Zerg,Zerg",
                "replay_result": "1",
            },
        },
        {
            "link": GUID_MID,
            "url": URL_MID,
            "md5": "b" * 32,
            "create_time": 1750000000,
            "attributes": {
                "map_title": "Circuit Breaker",
                "replay_player_names": "Other,oooweiwei",
                "replay_player_races": "Protoss,Terran",
            },
        },
    ],
    "game_results": [
        {
            "match_guid": GUID_NEW,
            "create_time": 1780000000,
            "attributes": {"mapName": "\x07Backrooms \x051.1"},
            "players": [
                {"toon": "oooweiwei", "result": "win", "attributes": {"race": "zerg"}},
                {"toon": "PlutoV2.0", "result": "loss", "attributes": {"race": "zerg"}},
            ],
        },
        {
            "match_guid": GUID_MID,
            "create_time": 1750000000,
            "attributes": {"mapName": "Circuit Breaker"},
            "players": [
                {"toon": "Other", "result": "win", "attributes": {"race": "protoss"}},
                {"toon": "OOOWEIWEI", "result": "loss", "attributes": {"race": "terran"}},
            ],
        },
        {
            "match_guid": "MM-NOT-IN-REPLAYS",
            "create_time": 1790000000,
            "attributes": {"mapName": "Ignored"},
            "players": [],
        },
    ],
}
PROFILE_URL = f"{BASE}/web-api/v2/aurora-profile-by-toon/oooweiwei/30?request_flags=scr_profile"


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
    def test_replay_and_rep_extensions(self):
        self.assertEqual(client.extract_replay_urls({"a": [{"u": URL_NEW}]}), [URL_NEW])
        rep = "https://e.com/a/B.REP?token=1"
        self.assertEqual(client.extract_replay_urls([rep]), [rep])

    def test_found_under_replay_url_like_key(self):
        url = "https://example.com/download/42"
        payload = {"game": {"replay_url": url, "other_url": "https://example.com/x"}}
        self.assertEqual(client.extract_replay_urls(payload), [url])

    def test_dedup_and_order(self):
        self.assertEqual(
            client.extract_replay_urls({"p": [URL_OLD, URL_NEW, URL_OLD]}), [URL_OLD, URL_NEW]
        )

    def test_missing_or_non_http(self):
        self.assertEqual(client.extract_replay_urls({"m": "x"}), [])
        self.assertEqual(client.extract_replay_urls(None), [])
        self.assertEqual(client.extract_replay_urls("https://e.com/page.html"), [])
        self.assertEqual(client.extract_replay_urls({"f": "C:/replays/a.replay"}), [])


class FetchAuroraProfileTests(unittest.TestCase):
    def test_url_params_timeout_and_proxy_bypass(self):
        api = FakeApi({PROFILE_URL: j(PROFILE)})
        with api.patch() as build_opener:
            data = client.fetch_aurora_profile(50123, "oooweiwei", timeout=3.0)
        self.assertEqual(data, PROFILE)
        self.assertEqual(api.urls, [PROFILE_URL])
        self.assertEqual(api.opener.open.call_args[1]["timeout"], 3.0)
        (handler,) = build_opener.call_args[0]
        self.assertIsInstance(handler, urllib.request.ProxyHandler)
        self.assertEqual(handler.proxies, {})

    def test_gateway_and_flags(self):
        url = f"{BASE}/web-api/v2/aurora-profile-by-toon/bob/45?request_flags=x"
        api = FakeApi({url: j({})})
        with api.patch():
            client.fetch_aurora_profile(50123, "bob", gateway=45, request_flags="x")
        self.assertEqual(api.urls, [url])

    def test_nickname_is_url_encoded(self):
        api = FakeApi({})
        with api.patch(), self.assertRaises(client.PlayerNotFoundError):
            client.fetch_aurora_profile(50123, "한글 닉/네임?#")
        self.assertEqual(
            api.urls[0],
            f"{BASE}/web-api/v2/aurora-profile-by-toon/"
            "%ED%95%9C%EA%B8%80%20%EB%8B%89%2F%EB%84%A4%EC%9E%84%3F%23/30"
            "?request_flags=scr_profile",
        )

    def test_404_is_player_not_found(self):
        with FakeApi({}).patch():
            with self.assertRaises(client.PlayerNotFoundError) as ctx:
                client.fetch_aurora_profile(50123, "ghost")
        self.assertIn("ghost", str(ctx.exception))

    def test_no_legacy_fallback_on_http_error(self):
        api = FakeApi({})
        with api.patch(), self.assertRaises(client.PlayerNotFoundError):
            client.fetch_aurora_profile(50123, "ghost")
        self.assertEqual(len(api.urls), 1)

    def test_server_error_is_request_error_not_not_found(self):
        err = urllib.error.HTTPError("u", 500, "boom", {}, None)
        with FakeApi({PROFILE_URL: err}).patch(), self.assertRaises(client.ApiRequestError) as ctx:
            client.fetch_aurora_profile(50123, "oooweiwei")
        self.assertNotIsInstance(ctx.exception, client.PlayerNotFoundError)
        self.assertEqual(ctx.exception.status, 500)

    def test_timeout_is_request_error(self):
        with FakeApi({PROFILE_URL: socket.timeout("t")}).patch():
            with self.assertRaises(client.ApiRequestError):
                client.fetch_aurora_profile(50123, "oooweiwei")

    def test_invalid_json_and_non_utf8_are_response_errors(self):
        for body in (b"nope", b"\xff\xfe"):
            with FakeApi({PROFILE_URL: body}).patch():
                with self.assertRaises(client.ApiResponseError):
                    client.fetch_aurora_profile(50123, "oooweiwei")

    def test_gateway_errors_are_api_errors(self):
        self.assertTrue(issubclass(client.GatewayRequestError, client.ApiRequestError))
        self.assertTrue(issubclass(client.GatewayResponseError, client.ApiResponseError))


class ValidCreateTimeTests(unittest.TestCase):
    def test_valid_values_pass_through(self):
        for value in (1, 1700000000, 4294967294):
            self.assertEqual(client.valid_create_time(value), value)

    def test_invalid_values_become_none(self):
        for value in (None, True, False, 0, -1, 4294967295, 4294967296, 10**30,
                      1.5e9, "1700000000", [], {}):
            with self.subTest(value=value):
                self.assertIsNone(client.valid_create_time(value))

    def test_parse_treats_sentinel_as_none_and_sorts_it_last(self):
        profile = {
            "replays": [
                {"link": "S", "url": URL_NEW, "create_time": 4294967295},
                {"link": "R1", "url": URL_MID, "create_time": 1700000000},
                {"link": "N", "url": URL_OLD},
                {"link": "R2", "url": URL_OLD, "create_time": 1780000000},
                {"link": "B", "url": URL_OLD, "create_time": "bad"},
            ]
        }
        entries = client.parse_profile_replays(profile)
        self.assertEqual([e["match_id"] for e in entries], ["R2", "R1", "S", "N", "B"])
        self.assertEqual(
            [e["create_time"] for e in entries], [1780000000, 1700000000, None, None, None]
        )

    def test_resolve_create_time_from_match_info(self):
        info = {
            "replays": [
                "junk",
                {"url": URL_OLD, "create_time": 4294967295},
                {"url": URL_MID, "create_time": 1700000001},
                {"url": URL_NEW, "create_time": 1700000002},
            ]
        }
        self.assertEqual(client.resolve_create_time_from_match_info(info), 1700000001)
        self.assertEqual(client.resolve_create_time_from_match_info(info, URL_NEW), 1700000002)
        self.assertEqual(client.resolve_create_time_from_match_info(info, URL_OLD), 1700000001)
        for bad in ({}, {"replays": [{"create_time": 4294967295}]}, None, [], "x"):
            self.assertIsNone(client.resolve_create_time_from_match_info(bad))

    def test_fill_backfills_create_time_when_url_present(self):
        api = FakeApi({info_url(GUID_NEW): j(info_body())})
        entry = {"match_id": GUID_NEW, "url": URL_NEW, "md5": "0" * 32, "create_time": None}
        with api.patch():
            self.assertTrue(client.fill_missing_replay_url(50123, entry))
        self.assertEqual(api.urls, [info_url(GUID_NEW)])
        self.assertEqual(entry["create_time"], 1780000000)
        self.assertEqual((entry["url"], entry["md5"]), (URL_NEW, "0" * 32))

    def test_fill_fills_url_md5_and_create_time_together(self):
        api = FakeApi({info_url(GUID_NEW): j(info_body())})
        entry = {"match_id": GUID_NEW, "url": None, "md5": None, "create_time": None}
        with api.patch():
            self.assertTrue(client.fill_missing_replay_url(50123, entry))
        self.assertEqual(
            (entry["url"], entry["md5"], entry["create_time"]), (URL_NEW, MD5_INFO, 1780000000)
        )

    def test_fill_leaves_create_time_none_when_info_has_only_sentinel(self):
        info = {"replays": [{"url": URL_NEW, "create_time": 4294967295}]}
        api = FakeApi({info_url(GUID_NEW): j(info)})
        entry = {"match_id": GUID_NEW, "url": URL_NEW, "md5": None, "create_time": None}
        with api.patch():
            self.assertTrue(client.fill_missing_replay_url(50123, entry))
        self.assertIsNone(entry["create_time"])


class ParseProfileReplaysTests(unittest.TestCase):
    def setUp(self):
        self.entries = client.parse_profile_replays(PROFILE, "oooweiwei")

    def test_sorted_newest_first(self):
        self.assertEqual(
            [e["match_id"] for e in self.entries], [GUID_NEW, GUID_MID, GUID_OLD]
        )

    def test_control_chars_stripped_from_map(self):
        self.assertEqual(self.entries[0]["map"], "Backrooms 1.1")
        self.assertEqual(self.entries[2]["map"], "Fighting Spirit")

    def test_fields_and_join_by_match_guid(self):
        new = self.entries[0]
        self.assertEqual(new["url"], URL_NEW)
        self.assertEqual(new["md5"], "a" * 32)
        self.assertEqual(new["create_time"], 1780000000)
        self.assertEqual(new["result"], "win")
        self.assertEqual(
            [(p["toon"], p["race"], p["result"]) for p in new["players"]],
            [("oooweiwei", "zerg", "win"), ("PlutoV2.0", "zerg", "loss")],
        )

    def test_unused_lobby_slots_are_excluded(self):
        unused = {"toon": "", "result": "undecided", "attributes": {"type": "none"}}
        profile = {
            "replays": [{"link": "G", "url": URL_NEW, "create_time": 1}],
            "game_results": [
                {
                    "match_guid": "G",
                    "players": [
                        {"toon": "me", "result": "win", "attributes": {"race": "zerg"}},
                        dict(unused),
                        {"toon": "\x07", "result": "undecided", "attributes": {}},
                        {"toon": "foe", "result": "loss", "attributes": {"race": "terran"}},
                        dict(unused),
                        dict(unused),
                        dict(unused),
                        {"result": "undecided", "attributes": {"type": "none"}},
                    ],
                }
            ],
        }
        (entry,) = client.parse_profile_replays(profile, "me")
        self.assertEqual([p["toon"] for p in entry["players"]], ["me", "foe"])
        self.assertEqual(entry["result"], "win")
        self.assertEqual(
            client.summarize_replay(entry),
            f"매치 G | 플레이어=me(Z) vs foe(T) | 결과=win | 리플레이: {URL_NEW}",
        )

    def test_toon_match_is_case_insensitive(self):
        self.assertEqual(self.entries[1]["result"], "loss")

    def test_replay_without_game_result_falls_back_to_attributes(self):
        old = self.entries[2]
        self.assertIsNone(old["result"])
        self.assertEqual(
            [(p["toon"], p["race"]) for p in old["players"]],
            [("oooweiwei", "Terran"), ("Rival", "Protoss")],
        )

    def test_result_none_without_toon_or_for_other_toon(self):
        self.assertIsNone(client.parse_profile_replays(PROFILE)[0]["result"])
        self.assertIsNone(client.parse_profile_replays(PROFILE, "nobody")[0]["result"])

    def test_missing_url_falls_back_to_scan_then_none(self):
        profile = {
            "replays": [
                {"link": "A", "create_time": 2, "download": {"x": URL_NEW}},
                {"link": "B", "create_time": 1},
            ]
        }
        a, b = client.parse_profile_replays(profile)
        self.assertEqual(a["url"], URL_NEW)
        self.assertIsNone(b["url"])

    def test_tolerates_missing_or_malformed_sections(self):
        self.assertEqual(client.parse_profile_replays({}), [])
        self.assertEqual(client.parse_profile_replays({"replays": "x"}), [])
        entries = client.parse_profile_replays(
            {"replays": [{"link": "A"}, "junk", {"link": "B", "create_time": "bad"}]}
        )
        self.assertEqual([e["match_id"] for e in entries], ["A", "B"])
        self.assertEqual(entries[0]["map"], "")

    def test_non_dict_profile_raises(self):
        with self.assertRaises(client.ApiResponseError):
            client.parse_profile_replays([])

    def test_clean_text(self):
        self.assertEqual(client.clean_text("\x07Backrooms \x051.1"), "Backrooms 1.1")


class SummarizeReplayTests(unittest.TestCase):
    def test_full_line(self):
        entry = client.parse_profile_replays(PROFILE, "oooweiwei")[0]
        self.assertEqual(
            client.summarize_replay(entry),
            f"매치 {GUID_NEW} | 맵=Backrooms 1.1 | 플레이어=oooweiwei(Z) vs PlutoV2.0(Z)"
            f" | 결과=win | 리플레이: {URL_NEW}",
        )

    def test_missing_url_and_result(self):
        entry = {
            "match_id": "X", "url": None, "map": "", "players": [], "result": None,
        }
        self.assertEqual(client.summarize_replay(entry), "매치 X | (리플레이 URL 없음)")


INFO_BASE = f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo"
MD5_INFO = "c" * 32


def info_url(match_id):
    return f"{INFO_BASE}/{match_id}"


def info_body(url=URL_NEW, md5=MD5_INFO):
    return {
        "replays": [
            {"url": url, "md5": md5, "create_time": 1780000000},
            {"url": f"{GCS}/other.replay", "md5": "d" * 32, "create_time": 1780000001},
        ],
        "players": [],
    }


class MatchInfoTests(unittest.TestCase):
    def test_fetch_match_info_url_encoding_timeout_and_proxy_bypass(self):
        api = FakeApi({f"{INFO_BASE}/MM-A%2FB%20C": j(info_body())})
        with api.patch() as build_opener:
            data = client.fetch_match_info(50123, "MM-A/B C", timeout=3)
        self.assertEqual(data, info_body())
        self.assertEqual(api.urls, [f"{INFO_BASE}/MM-A%2FB%20C"])
        build_opener.assert_called_once()
        proxy_handler = build_opener.call_args.args[0]
        self.assertEqual(proxy_handler.proxies, {})
        self.assertEqual(api.opener.open.call_args.kwargs["timeout"], 3)

    def test_fetch_match_info_errors(self):
        with FakeApi({}).patch(), self.assertRaises(client.ApiRequestError) as ctx:
            client.fetch_match_info(50123, GUID_NEW)
        self.assertEqual(ctx.exception.status, 404)
        with FakeApi({info_url(GUID_NEW): b"not json"}).patch(), self.assertRaises(
            client.ApiResponseError
        ):
            client.fetch_match_info(50123, GUID_NEW)

    def test_resolve_first_replay_url_and_md5(self):
        self.assertEqual(
            client.resolve_replay_from_match_info(info_body()), (URL_NEW, MD5_INFO)
        )

    def test_resolve_skips_invalid_entries_and_keeps_matching_md5(self):
        info = {
            "replays": [
                "junk",
                {"url": "", "md5": "1" * 32},
                {"md5": "2" * 32},
                {"url": "C:/local.replay", "md5": "3" * 32},
                {"url": URL_MID, "md5": "4" * 32},
                {"url": URL_OLD, "md5": "5" * 32},
            ]
        }
        self.assertEqual(client.resolve_replay_from_match_info(info), (URL_MID, "4" * 32))

    def test_resolve_url_without_md5(self):
        info = {"replays": [{"url": URL_MID}]}
        self.assertEqual(client.resolve_replay_from_match_info(info), (URL_MID, None))

    def test_resolve_falls_back_to_extract_replay_urls(self):
        info = {"replays": [{"url": ""}], "game": {"replay_download": URL_OLD}}
        self.assertEqual(client.resolve_replay_from_match_info(info), (URL_OLD, None))
        self.assertEqual(
            client.resolve_replay_from_match_info({"x": [URL_MID]}), (URL_MID, None)
        )

    def test_resolve_nothing_found(self):
        for info in ({}, {"replays": []}, {"replays": None}, [], None, "x"):
            self.assertEqual(client.resolve_replay_from_match_info(info), (None, None))

    def test_fill_missing_replay_url(self):
        api = FakeApi({info_url(GUID_NEW): j(info_body())})
        entry = {"match_id": GUID_NEW, "url": None, "md5": None}
        with api.patch():
            self.assertTrue(client.fill_missing_replay_url(50123, entry))
        self.assertEqual((entry["url"], entry["md5"]), (URL_NEW, MD5_INFO))

    def test_fill_does_not_request_when_url_present_or_no_match_id(self):
        api = FakeApi({})
        with api.patch():
            entry = {"match_id": GUID_NEW, "url": URL_OLD, "md5": "0" * 32, "create_time": 1700000000}
            self.assertTrue(client.fill_missing_replay_url(50123, entry))
            self.assertFalse(client.fill_missing_replay_url(50123, {"match_id": "", "url": None}))
        self.assertEqual(api.urls, [])
        self.assertEqual(entry["md5"], "0" * 32)

    def test_fill_keeps_existing_md5_when_info_has_none_and_reports_not_found(self):
        api = FakeApi({info_url(GUID_NEW): j({"replays": [{"url": URL_NEW}]}),
                       info_url(GUID_MID): j({"replays": []})})
        with api.patch():
            entry = {"match_id": GUID_NEW, "url": None, "md5": "e" * 32}
            self.assertTrue(client.fill_missing_replay_url(50123, entry))
            self.assertEqual((entry["url"], entry["md5"]), (URL_NEW, "e" * 32))
            empty = {"match_id": GUID_MID, "url": None, "md5": None}
            self.assertFalse(client.fill_missing_replay_url(50123, empty))
        self.assertIsNone(empty["url"])


class MatchesCliFallbackTests(unittest.TestCase):
    ARGS = ["matches", "--toon", "oooweiwei", "--port", "50123"]

    def profile(self):
        # GUID_NEW has no URL (like other players' accounts); GUID_MID keeps its own.
        data = json.loads(json.dumps(PROFILE))
        for r in data["replays"]:
            if r["link"] == GUID_NEW:
                r["url"] = ""
            if r["link"] == GUID_OLD:
                r["url"] = None
        return data

    def run_cli(self, routes, argv=None):
        out, err = io.StringIO(), io.StringIO()
        api = FakeApi(routes)
        with api.patch(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv or self.ARGS)
        return code, out.getvalue(), err.getvalue(), api

    def test_missing_urls_resolved_via_playerinfo(self):
        routes = {
            PROFILE_URL: j(self.profile()),
            info_url(GUID_NEW): j(info_body(URL_NEW)),
            info_url(GUID_OLD): j(info_body(URL_OLD)),
        }
        code, out, err, api = self.run_cli(routes)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertIn(f"리플레이: {URL_NEW}", out)
        self.assertIn(f"리플레이: {URL_MID}", out)
        self.assertIn(f"리플레이: {URL_OLD}", out)
        self.assertEqual(api.urls, [PROFILE_URL, info_url(GUID_NEW), info_url(GUID_OLD)])

    def test_only_limited_entries_trigger_lookups(self):
        routes = {PROFILE_URL: j(self.profile()), info_url(GUID_NEW): j(info_body(URL_NEW))}
        code, out, _, api = self.run_cli(routes, self.ARGS + ["--limit", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(api.urls, [PROFILE_URL, info_url(GUID_NEW)])
        self.assertIn(URL_NEW, out)

    def test_fallback_failure_warns_and_continues(self):
        routes = {PROFILE_URL: j(self.profile()), info_url(GUID_OLD): j({"replays": []})}
        code, out, err, _ = self.run_cli(routes)  # GUID_NEW lookup -> 404
        self.assertEqual(code, 0)
        self.assertIn("경고", err)
        self.assertIn(GUID_NEW, err)
        lines = out.splitlines()
        self.assertIn(f"매치 {GUID_NEW}", lines[1])
        self.assertIn("(리플레이 URL 없음)", lines[1])
        self.assertIn(f"리플레이: {URL_MID}", lines[2])
        self.assertIn("(리플레이 URL 없음)", lines[3])


class MatchesCliTests(unittest.TestCase):
    ARGS = ["matches", "--toon", "oooweiwei", "--port", "50123"]

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_default_summary_lines_newest_first_single_request(self):
        api = FakeApi({PROFILE_URL: j(PROFILE)})
        with api.patch():
            code, out, err = self.run_cli(self.ARGS)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(api.urls, [PROFILE_URL])
        lines = out.splitlines()
        self.assertIn("최근 매치 3건", lines[0])
        self.assertEqual(
            lines[1],
            f"매치 {GUID_NEW} | 맵=Backrooms 1.1 | 플레이어=oooweiwei(Z) vs PlutoV2.0(Z)"
            f" | 결과=win | 리플레이: {URL_NEW}",
        )
        self.assertIn(f"매치 {GUID_MID} | 맵=Circuit Breaker", lines[2])
        self.assertIn("결과=loss", lines[2])
        self.assertIn(f"매치 {GUID_OLD} | 맵=Fighting Spirit", lines[3])
        self.assertNotIn("결과=", lines[3])
        self.assertNotIn("\x07", out)

    def test_limit(self):
        with FakeApi({PROFILE_URL: j(PROFILE)}).patch():
            code, out, _ = self.run_cli(self.ARGS + ["--limit", "2"])
        self.assertEqual(code, 0)
        self.assertIn(GUID_NEW, out)
        self.assertIn(GUID_MID, out)
        self.assertNotIn(GUID_OLD, out)

    def test_invalid_limit_exits_1(self):
        code, _, err = self.run_cli(self.ARGS + ["--limit", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--limit", err)

    def test_gateway_option(self):
        url = f"{BASE}/web-api/v2/aurora-profile-by-toon/oooweiwei/45?request_flags=scr_profile"
        api = FakeApi({url: j({"replays": []})})
        with api.patch():
            code, out, _ = self.run_cli(self.ARGS + ["--gateway", "45"])
        self.assertEqual(code, 0)
        self.assertEqual(api.urls, [url])
        self.assertIn("최근 리플레이가 없습니다", out)

    def test_raw_prints_full_profile_json(self):
        with FakeApi({PROFILE_URL: j(PROFILE)}).patch():
            code, out, _ = self.run_cli(self.ARGS + ["--raw"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), PROFILE)
        self.assertNotIn("매치 ", out)

    def test_autodetects_port(self):
        api = FakeApi({PROFILE_URL: j(PROFILE)})
        with api.patch(), mock.patch.object(client, "detect_port", return_value=(50123, [])) as dp:
            code, _, _ = self.run_cli(["matches", "--toon", "oooweiwei"])
        self.assertEqual(code, 0)
        dp.assert_called_once()

    def test_player_not_found_exits_1(self):
        with FakeApi({}).patch():
            code, out, err = self.run_cli(["matches", "--toon", "ghost", "--port", "50123"])
        self.assertEqual(code, 1)
        self.assertIn("오류", err)
        self.assertIn("ghost", err)
        self.assertEqual(out, "")

    def test_raw_404_exits_1(self):
        with FakeApi({}).patch():
            code, out, err = self.run_cli(["matches", "--toon", "ghost", "--port", "50123", "--raw"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("ghost", err)

    def test_request_failure_exits_1(self):
        with FakeApi({PROFILE_URL: socket.timeout("t")}).patch():
            code, out, err = self.run_cli(self.ARGS)
        self.assertEqual(code, 1)
        self.assertIn("오류", err)
        self.assertEqual(out, "")

    def test_bad_response_exits_1(self):
        for body in (b"<html>", b"[]"):
            with FakeApi({PROFILE_URL: j([]) if body == b"[]" else body}).patch():
                code, _, err = self.run_cli(self.ARGS)
            self.assertEqual(code, 1)
            self.assertIn("해석", err)

    def test_no_process_exits_1(self):
        with mock.patch.object(client, "detect_port", side_effect=client.ProcessNotFoundError("x")):
            code, _, err = self.run_cli(["matches", "--toon", "bob"])
        self.assertEqual(code, 1)
        self.assertIn("StarCraft.exe", err)

    def test_toon_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["matches"])


if __name__ == "__main__":
    unittest.main()
