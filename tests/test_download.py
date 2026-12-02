import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from scr_collector import cli, downloader  # noqa: E402
from scr_collector.storage import Storage  # noqa: E402
from test_replay import make_rep  # noqa: E402

BASE = "http://127.0.0.1:50123"
PROFILE_URL = f"{BASE}/web-api/v2/aurora-profile-by-toon/oooweiwei/30?request_flags=scr_profile"
GCS = "https://storage.googleapis.com/starcraft-user-uploads-prod/S1-replays"

BODY_A = b"replay-bytes-A" * 100
BODY_B = b"replay-bytes-B" * 100
BODY_C = b"replay-bytes-C" * 100


def md5_of(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


class FakeHttpResponse:
    def __init__(self, body: bytes, content_length: int | None = None, fail_after: int | None = None):
        self._buf = io.BytesIO(body)
        self._fail_after = fail_after
        self._read = 0
        length = len(body) if content_length is None else content_length
        self.headers = {"Content-Length": str(length)}

    def read(self, n=-1):
        if self._fail_after is not None and self._read >= self._fail_after:
            raise ConnectionResetError("connection reset")
        data = self._buf.read(n if self._fail_after is None else min(n, 10))
        self._read += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_urlopen(routes):
    """Return a urlopen replacement serving `routes` (url -> bytes | exception | response)."""
    calls = []

    def _urlopen(url, timeout=None, **kwargs):
        calls.append((url, timeout))
        result = routes.get(url)
        if result is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, bytes):
            return FakeHttpResponse(result)
        return result

    _urlopen.calls = calls
    return _urlopen


class StorageTests(unittest.TestCase):
    def test_creates_db_and_parent_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "nested" / "data" / "state.db"
            with Storage(db):
                pass
            self.assertTrue(db.is_file())
            conn = sqlite3.connect(db)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(replays)")]
            pk = [r[1] for r in conn.execute("PRAGMA table_info(replays)") if r[5]]
            conn.close()
        self.assertEqual(
            cols,
            ["match_id", "toon", "gateway", "map", "result", "md5", "url",
             "file_path", "create_time", "downloaded_at"],
        )
        self.assertEqual(pk, ["match_id"])

    def test_has_match_and_record_download_persist_across_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            with Storage(db) as s:
                self.assertFalse(s.has_match("MM-1"))
                self.assertTrue(
                    s.record_download(
                        "MM-1", toon="t", gateway=30, map="투혼 1.4", result="win",
                        md5="a" * 32, url="https://x/a.replay", file_path=Path(tmp) / "a.rep",
                        create_time=1700000000,
                    )
                )
                self.assertTrue(s.has_match("MM-1"))
                self.assertFalse(s.has_match("MM-2"))
            with Storage(db) as s:
                self.assertTrue(s.has_match("MM-1"))
                self.assertFalse(s.record_download("MM-1", toon="other"))
            conn = sqlite3.connect(db)
            rows = conn.execute(
                "SELECT toon, gateway, map, result, md5, url, create_time, downloaded_at "
                "FROM replays"
            ).fetchall()
            conn.close()
        self.assertEqual(len(rows), 1)
        toon, gateway, map_name, result, md5, url, create_time, downloaded_at = rows[0]
        self.assertEqual((toon, gateway, map_name, result), ("t", 30, "투혼 1.4", "win"))
        self.assertEqual((md5, url, create_time), ("a" * 32, "https://x/a.replay", 1700000000))
        self.assertTrue(downloaded_at)

    def test_close_releases_connection(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Storage(Path(tmp) / "state.db")
            s.close()
            with self.assertRaises(sqlite3.ProgrammingError):
                s.has_match("x")


class SanitizeFilenameTests(unittest.TestCase):
    def test_illegal_characters_replaced(self):
        out = downloader.sanitize_filename('a<b>c:d"e/f\\g|h?i*j')
        self.assertEqual(out, "a_b_c_d_e_f_g_h_i_j")

    def test_control_characters_replaced(self):
        out = downloader.sanitize_filename("Map\x07Name\x00\n\x1f")
        self.assertEqual(out, "Map_Name___")
        self.assertFalse(any(ord(c) < 0x20 for c in out))

    def test_korean_and_dots_preserved(self):
        self.assertEqual(downloader.sanitize_filename("투혼 1.4"), "투혼 1.4")

    def test_trailing_dots_and_spaces_stripped(self):
        self.assertEqual(downloader.sanitize_filename("  name. . "), "name")

    def test_empty_becomes_placeholder(self):
        self.assertEqual(downloader.sanitize_filename(""), "_")
        self.assertEqual(downloader.sanitize_filename(" ..  "), "_")
        self.assertEqual(downloader.sanitize_filename(None), "_")

    def test_reserved_device_names_prefixed(self):
        self.assertEqual(downloader.sanitize_filename("CON"), "_CON")
        self.assertEqual(downloader.sanitize_filename("nul.txt"), "_nul.txt")
        self.assertEqual(downloader.sanitize_filename("console"), "console")

    def test_length_trimmed(self):
        out = downloader.sanitize_filename("가" * 500)
        self.assertEqual(len(out), downloader.MAX_COMPONENT_LENGTH)
        self.assertEqual(downloader.sanitize_filename("abc def", 4), "abc")


class BuildReplayFilenameTests(unittest.TestCase):
    ENTRY = {
        "match_id": "MM-44DC52CE-EE40-11F1-8309-FA167BDDA520",
        "map": "투혼 1.4",
        "create_time": 1780000000,
    }

    def test_full_entry(self):
        # 1780000000 -> 2026-05-28 20:26:40 UTC
        self.assertEqual(
            downloader.build_replay_filename(self.ENTRY, "oooweiwei"),
            "20260528_202640_oooweiwei_투혼 1.4_44DC52CE.rep",
        )

    def test_missing_fields_fall_back(self):
        name = downloader.build_replay_filename({"match_id": "MM-ABCDEF12-1"}, "t")
        self.assertEqual(name, "unknown_t_ABCDEF12.rep")
        name = downloader.build_replay_filename({}, "t")
        self.assertEqual(name, "unknown_t_noid.rep")

    def test_hash_fallback_when_match_id_missing(self):
        entry = {"url": "https://example.com/a.replay", "create_time": 1780000000}
        name = downloader.build_replay_filename(entry, "t")
        self.assertRegex(name, r"^20260528_202640_t_[0-9A-F]{8}\.rep$")
        self.assertEqual(name, downloader.build_replay_filename(dict(entry), "t"))

    def test_invalid_values_fall_back(self):
        entry = {"match_id": None, "map": None, "create_time": "bad"}
        self.assertEqual(downloader.build_replay_filename(entry, "t"), "unknown_t_noid.rep")
        entry = {"match_id": "x", "map": "", "create_time": 10**30}
        self.assertTrue(downloader.build_replay_filename(entry, "t").startswith("unknown_"))

    def test_sentinel_and_non_positive_create_time_is_unknown(self):
        for value in (4294967295, 4294967296, 0, -5, None, True, 1.5e9, "1700000000"):
            with self.subTest(value=value):
                name = downloader.build_replay_filename(
                    {"match_id": "MM-ABCDEF12-1", "create_time": value}, "t"
                )
                self.assertEqual(name, "unknown_t_ABCDEF12.rep")
                self.assertNotIn("21060207", name)

    def test_illegal_characters_and_extension(self):
        entry = {"match_id": "MM-1234ABCD-X", "map": 'A<B>:"/\\|?*', "create_time": 0}
        name = downloader.build_replay_filename(entry, 'bad/nick:name')
        self.assertTrue(name.endswith(".rep"))
        self.assertNotRegex(name, r'[<>:"/\\|?*\x00-\x1f]')
        self.assertIn("bad_nick_name", name)

    def test_milliseconds_are_not_valid_seconds(self):
        entry = {"match_id": "MM-1", "map": "m", "create_time": 1780000000000}
        self.assertTrue(downloader.build_replay_filename(entry, "t").startswith("unknown_"))


def _match(players, result=None, **extra):
    entry = {
        "match_id": "MM-AA0E2406-EE40-11F1-8309-FA167BDDA520",
        "create_time": 1780000000,
        "map": "Attitude SE 2.1",
        "players": [
            {"toon": t, "race": r, "result": None} for t, r in players
        ],
        "result": result,
    }
    entry.update(extra)
    return entry


class MatchupFilenameTests(unittest.TestCase):
    def test_full_1v1_with_win(self):
        entry = _match([("._.13", "protoss"), ("ryun11111", "terran")], "win")
        self.assertEqual(
            downloader.build_replay_filename(entry, "._.13"),
            "20260528_202640_._.13(P)_vs_ryun11111(T)_W_Attitude SE 2.1_AA0E2406.rep",
        )

    def test_tracked_player_first_even_when_listed_second(self):
        entry = _match([("ryun11111", "terran"), ("PlutoV2.0", "protoss")], "loss")
        self.assertEqual(
            downloader.build_replay_filename(entry, "plutov2.0"),
            "20260528_202640_PlutoV2.0(P)_vs_ryun11111(T)_L_Attitude SE 2.1_AA0E2406.rep",
        )

    def test_missing_races(self):
        entry = _match([("PlutoV2.0", ""), ("ryun11111", "")], "win")
        self.assertEqual(
            downloader.build_replay_filename(entry, "PlutoV2.0"),
            "20260528_202640_PlutoV2.0_vs_ryun11111_W_Attitude SE 2.1_AA0E2406.rep",
        )

    def test_partial_race(self):
        entry = _match([("PlutoV2.0", "zerg"), ("ryun11111", "")])
        self.assertEqual(
            downloader.build_replay_filename(entry, "PlutoV2.0"),
            "20260528_202640_PlutoV2.0(Z)_vs_ryun11111_Attitude SE 2.1_AA0E2406.rep",
        )

    def test_result_omitted_when_unknown_or_draw(self):
        for result in (None, "", "draw", "undecided", "tie", 5):
            with self.subTest(result=result):
                entry = _match([("a", "zerg"), ("b", "terran")], result)
                self.assertEqual(
                    downloader.build_replay_filename(entry, "a"),
                    "20260528_202640_a(Z)_vs_b(T)_Attitude SE 2.1_AA0E2406.rep",
                )

    def test_missing_opponent_falls_back_to_toon(self):
        entry = _match([("PlutoV2.0", "protoss")], "win")
        self.assertEqual(
            downloader.build_replay_filename(entry, "PlutoV2.0"),
            "20260528_202640_PlutoV2.0(P)_W_Attitude SE 2.1_AA0E2406.rep",
        )
        entry = _match([], "loss")
        self.assertEqual(
            downloader.build_replay_filename(entry, "PlutoV2.0"),
            "20260528_202640_PlutoV2.0_L_Attitude SE 2.1_AA0E2406.rep",
        )

    def test_tracked_not_in_players_falls_back_to_toon(self):
        entry = _match([("x", "zerg"), ("y", "terran")], "win")
        self.assertEqual(
            downloader.build_replay_filename(entry, "PlutoV2.0"),
            "20260528_202640_PlutoV2.0_W_Attitude SE 2.1_AA0E2406.rep",
        )

    def test_more_than_two_players_falls_back_to_toon(self):
        entry = _match([("a", "zerg"), ("b", "terran"), ("c", "protoss")], "win")
        self.assertEqual(
            downloader.build_replay_filename(entry, "a"),
            "20260528_202640_a(Z)_W_Attitude SE 2.1_AA0E2406.rep",
        )

    def test_empty_map_is_omitted(self):
        for map_name in ("", "   ", None):
            entry = _match([("a", "zerg"), ("b", "terran")], "win", map=map_name)
            self.assertEqual(
                downloader.build_replay_filename(entry, "a"),
                "20260528_202640_a(Z)_vs_b(T)_W_AA0E2406.rep",
            )

    def test_korean_names(self):
        entry = _match([("플루토", "zerg"), ("상대방", "terran")], "win", map="투혼 1.4")
        self.assertEqual(
            downloader.build_replay_filename(entry, "플루토"),
            "20260528_202640_플루토(Z)_vs_상대방(T)_W_투혼 1.4_AA0E2406.rep",
        )

    def test_windows_forbidden_characters_everywhere(self):
        entry = _match(
            [('a<b>:"c', "zerg"), ("d/e\\f|g?h*i", "terran")], "win", map='ma:p/"x"*?'
        )
        name = downloader.build_replay_filename(entry, 'a<b>:"c')
        self.assertEqual(
            name, "20260528_202640_a_b___c(Z)_vs_d_e_f_g_h_i(T)_W_ma_p__x____AA0E2406.rep"
        )
        self.assertNotRegex(name, r'[<>:"/\\|?*\x00-\x1f]')

    def test_control_chars_and_color_codes_removed(self):
        entry = _match([("\x07a\x01b", "zerg"), ("c\n d", "terran")], "win", map="m\t1")
        name = downloader.build_replay_filename(entry, "ab")
        self.assertNotRegex(name, r"[\x00-\x1f]")
        self.assertIn("ab(Z)_vs_c d(T)", name)

    def test_never_ends_with_dot_or_space_before_extension(self):
        entry = _match([("a.", "zerg"), ("b ", "terran")], "win", map="m. ")
        name = downloader.build_replay_filename(entry, "a.")
        self.assertTrue(name.endswith("_AA0E2406.rep"))
        self.assertFalse(name.startswith((".", " ")))

    def test_very_long_names_are_limited_and_keep_guid_and_extension(self):
        for entry, toon in (
            (_match([("가" * 300, "zerg"), ("b" * 300, "terran")], "win", map="맵" * 300), "가" * 300),
            (_match([("x" * 500, "zerg")], "loss", map="m" * 500), "x" * 500),
            (_match([], None, map="m" * 500), "t" * 500),
        ):
            with self.subTest(toon=toon[:3]):
                name = downloader.build_replay_filename(entry, toon)
                self.assertLessEqual(len(name), downloader.MAX_FILENAME_LENGTH)
                self.assertTrue(name.startswith("20260528_202640_"))
                self.assertTrue(name.endswith("_AA0E2406.rep"))

    def test_long_names_are_trimmed_to_exactly_the_limit(self):
        entry = _match([("a" * 40, "zerg"), ("b" * 40, "terran")], "win", map="m" * 200)
        with mock.patch.object(downloader, "MAX_FILENAME_LENGTH", 100):
            name = downloader.build_replay_filename(entry, "a" * 40)
        self.assertEqual(len(name), 100)
        self.assertTrue(name.endswith("_AA0E2406.rep"))
        self.assertIn("(Z)_vs_", name)


class DownloadReplayTests(unittest.TestCase):
    URL = f"{GCS}/2026/05/abc.replay"

    def download(self, tmp, routes, **kwargs):
        dest = Path(tmp) / "sub" / "dir" / "x.rep"
        with mock.patch("urllib.request.urlopen", fake_urlopen(routes)):
            return dest, downloader.download_replay(self.URL, dest, **kwargs)

    def test_success_writes_file_atomically_without_part_leftovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            urlopen = fake_urlopen({self.URL: BODY_A})
            dest = Path(tmp) / "sub" / "x.rep"
            with mock.patch("urllib.request.urlopen", urlopen):
                result = downloader.download_replay(self.URL, dest, timeout=7)
            self.assertEqual(result, dest)
            self.assertEqual(dest.read_bytes(), BODY_A)
            self.assertEqual(os.listdir(dest.parent), ["x.rep"])
            self.assertEqual(urlopen.calls, [(self.URL, 7)])

    def test_part_file_used_during_download_then_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "x.rep"
            seen = {}
            real_replace = os.replace

            def spy(src, dst):
                seen["src"] = Path(src)
                seen["src_existed"] = Path(src).exists()
                seen["dst_existed_before"] = Path(dst).exists()
                return real_replace(src, dst)

            with mock.patch("urllib.request.urlopen", fake_urlopen({self.URL: BODY_A})), \
                    mock.patch("os.replace", side_effect=spy):
                downloader.download_replay(self.URL, dest)
            self.assertTrue(seen["src_existed"])
            self.assertFalse(seen["dst_existed_before"])
            self.assertEqual(seen["src"].suffix, ".part")
            self.assertEqual(seen["src"].parent, dest.parent)
            self.assertFalse(seen["src"].exists())

    def test_http_error_cleans_up_and_keeps_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "x.rep"
            dest.write_bytes(b"old")
            with mock.patch("urllib.request.urlopen", fake_urlopen({})):
                with self.assertRaises(downloader.DownloadError):
                    downloader.download_replay(self.URL, dest)
            self.assertEqual(dest.read_bytes(), b"old")
            self.assertEqual(os.listdir(tmp), ["x.rep"])

    def test_midstream_failure_cleans_up_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "x.rep"
            resp = FakeHttpResponse(BODY_A, fail_after=20)
            with mock.patch("urllib.request.urlopen", fake_urlopen({self.URL: resp})):
                with self.assertRaises(downloader.DownloadError):
                    downloader.download_replay(self.URL, dest)
            self.assertEqual(os.listdir(tmp), [])

    def test_truncated_download_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "x.rep"
            resp = FakeHttpResponse(BODY_A, content_length=len(BODY_A) + 5)
            with mock.patch("urllib.request.urlopen", fake_urlopen({self.URL: resp})):
                with self.assertRaises(downloader.DownloadError):
                    downloader.download_replay(self.URL, dest)
            self.assertEqual(os.listdir(tmp), [])

    def test_md5_match(self):
        for expected in (md5_of(BODY_A), md5_of(BODY_A).upper()):
            with tempfile.TemporaryDirectory() as tmp:
                dest, result = self.download(tmp, {self.URL: BODY_A}, expected_md5=expected)
                self.assertEqual(result.read_bytes(), BODY_A)

    def test_md5_mismatch_raises_and_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "x.rep"
            with mock.patch("urllib.request.urlopen", fake_urlopen({self.URL: BODY_A})):
                with self.assertRaises(downloader.Md5MismatchError):
                    downloader.download_replay(self.URL, dest, expected_md5="0" * 32)
            self.assertEqual(os.listdir(tmp), [])

    def test_non_md5_expected_value_is_ignored(self):
        for bogus in (None, "", "short", "z" * 32, "a" * 31):
            with tempfile.TemporaryDirectory() as tmp:
                _, result = self.download(tmp, {self.URL: BODY_A}, expected_md5=bogus)
                self.assertEqual(result.read_bytes(), BODY_A)

    def test_does_not_strip_system_proxy(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("urllib.request.build_opener") as build_opener, \
                mock.patch("urllib.request.urlopen", fake_urlopen({self.URL: BODY_A})):
            downloader.download_replay(self.URL, Path(tmp) / "x.rep")
        build_opener.assert_not_called()


def _replay(guid, url, create_time, md5, map_title="투혼 1.4"):
    return {
        "link": guid,
        "url": url,
        "md5": md5,
        "create_time": create_time,
        "attributes": {"map_title": map_title},
    }


GUID_A = "MM-AAAAAAAA-EE40-11F1-8309-FA167BDDA520"
GUID_B = "MM-BBBBBBBB-EE40-11F1-8309-FA167BDDA520"
GUID_C = "MM-CCCCCCCC-EE40-11F1-8309-FA167BDDA520"
URL_A = f"{GCS}/2026/05/a.replay"
URL_B = f"{GCS}/2026/05/b.replay"
URL_C = f"{GCS}/2026/05/c.replay"

PROFILE = {
    "replays": [
        _replay(GUID_C, URL_C, 1700000300, md5_of(BODY_C), "Circuit Breaker"),
        _replay(GUID_B, URL_B, 1700000200, md5_of(BODY_B)),
        _replay(GUID_A, URL_A, 1700000100, md5_of(BODY_A)),
    ],
    "game_results": [
        {
            "match_guid": GUID_A,
            "players": [
                {"toon": "oooweiwei", "result": "win", "attributes": {"race": "zerg"}},
                {"toon": "Other", "result": "loss", "attributes": {"race": "terran"}},
            ],
        }
    ],
}


class FakeProfileApi:
    def __init__(self, profile, url=PROFILE_URL, extra=None):
        self.url = url
        self.extra = extra or {}
        self.opener = mock.Mock()
        self.opener.open = mock.Mock(side_effect=self._open)
        self.profile = profile
        self.urls = []

    def _open(self, url, timeout=None):
        self.urls.append(url)
        if url == self.url:
            payload = self.profile
        elif url in self.extra:
            payload = self.extra[url]
        else:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def patch(self):
        return mock.patch("urllib.request.build_opener", return_value=self.opener)


class DownloadCliTests(unittest.TestCase):
    def run_cli(self, tmp, routes, extra=(), profile=PROFILE, info=None):
        out, err = io.StringIO(), io.StringIO()
        argv = [
            "download", "--toon", "oooweiwei", "--port", "50123",
            "--out", str(Path(tmp) / "replays"), "--db", str(Path(tmp) / "data" / "state.db"),
            *extra,
        ]
        urlopen = fake_urlopen(routes)
        api = FakeProfileApi(profile, extra=info)
        with api.patch(), mock.patch("urllib.request.urlopen", urlopen), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        self.api_urls = api.urls
        return code, out.getvalue(), err.getvalue(), urlopen

    ROUTES = {URL_A: BODY_A, URL_B: BODY_B, URL_C: BODY_C}

    def rep_files(self, tmp):
        return sorted(p.name for p in (Path(tmp) / "replays" / "oooweiwei").glob("*"))

    def test_downloads_all_records_db_and_dedups_on_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, urlopen = self.run_cli(tmp, self.ROUTES)
            self.assertEqual(code, 0, err)
            self.assertIn("완료: 다운로드 3건, 중복 건너뜀 0건, 실패 0건", out)
            self.assertEqual(
                self.rep_files(tmp),
                [
                    "20231114_221500_oooweiwei(Z)_vs_Other(T)_W_투혼 1.4_AAAAAAAA.rep",
                    "20231114_221640_oooweiwei_투혼 1.4_BBBBBBBB.rep",
                    "20231114_221820_oooweiwei_Circuit Breaker_CCCCCCCC.rep",
                ],
            )
            folder = Path(tmp) / "replays" / "oooweiwei"
            self.assertEqual(
                (folder / "20231114_221500_oooweiwei(Z)_vs_Other(T)_W_투혼 1.4_AAAAAAAA.rep").read_bytes(), BODY_A
            )
            with Storage(Path(tmp) / "data" / "state.db") as s:
                for guid in (GUID_A, GUID_B, GUID_C):
                    self.assertTrue(s.has_match(guid))
            conn = sqlite3.connect(Path(tmp) / "data" / "state.db")
            row = conn.execute(
                "SELECT toon, gateway, map, result, md5, url, file_path FROM replays "
                "WHERE match_id = ?", (GUID_A,)
            ).fetchone()
            conn.close()
            self.assertEqual(row[:6], ("oooweiwei", 30, "투혼 1.4", "win", md5_of(BODY_A), URL_A))
            self.assertTrue(Path(row[6]).is_file())
            self.assertEqual(len(urlopen.calls), 3)

            code, out, err, urlopen = self.run_cli(tmp, self.ROUTES)
            self.assertEqual(code, 0, err)
            self.assertIn("완료: 다운로드 0건, 중복 건너뜀 3건, 실패 0건", out)
            self.assertEqual(urlopen.calls, [])
            self.assertEqual(len(self.rep_files(tmp)), 3)

    def test_limit_then_later_run_picks_up_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _, urlopen = self.run_cli(tmp, self.ROUTES, ["--limit", "1"])
            self.assertEqual(code, 0)
            self.assertIn("다운로드 1건, 중복 건너뜀 0건, 실패 0건", out)
            self.assertEqual([c[0] for c in urlopen.calls], [URL_C])
            code, out, _, _ = self.run_cli(tmp, self.ROUTES, ["--limit", "3"])
            self.assertIn("다운로드 2건, 중복 건너뜀 1건, 실패 0건", out)

    def test_failure_exits_1_but_continues_with_rest(self):
        routes = {URL_A: BODY_A, URL_C: BODY_C}  # URL_B -> 404
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, _ = self.run_cli(tmp, routes)
            self.assertEqual(code, 1)
            self.assertIn("완료: 다운로드 2건, 중복 건너뜀 0건, 실패 1건", out)
            self.assertIn(GUID_B, err)
            with Storage(Path(tmp) / "data" / "state.db") as s:
                self.assertTrue(s.has_match(GUID_A))
                self.assertTrue(s.has_match(GUID_C))
                self.assertFalse(s.has_match(GUID_B))
            self.assertEqual(len(self.rep_files(tmp)), 2)

            code, out, _, urlopen = self.run_cli(tmp, self.ROUTES)  # retry succeeds
            self.assertEqual(code, 0)
            self.assertIn("다운로드 1건, 중복 건너뜀 2건, 실패 0건", out)
            self.assertEqual([c[0] for c in urlopen.calls], [URL_B])

    def test_md5_mismatch_counts_as_failure_and_is_not_recorded(self):
        routes = {URL_A: BODY_A, URL_B: b"corrupted", URL_C: BODY_C}
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, _ = self.run_cli(tmp, routes)
            self.assertEqual(code, 1)
            self.assertIn("다운로드 2건, 중복 건너뜀 0건, 실패 1건", out)
            self.assertIn("MD5", err)
            with Storage(Path(tmp) / "data" / "state.db") as s:
                self.assertFalse(s.has_match(GUID_B))
            self.assertFalse(any(n.endswith(".part") for n in self.rep_files(tmp)))

    def test_missing_url_is_skipped_not_failed(self):
        profile = {
            "replays": [
                {"link": GUID_A, "create_time": 2, "attributes": {"map_title": "m"}},
                _replay(GUID_B, URL_B, 1, md5_of(BODY_B)),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, urlopen = self.run_cli(tmp, self.ROUTES, profile=profile)
            self.assertEqual(code, 0, err)
            self.assertIn("완료: 다운로드 1건, 중복 건너뜀 0건, 실패 0건", out)
            self.assertIn("URL 없음 1건", out)
            self.assertEqual([c[0] for c in urlopen.calls], [URL_B])
            with Storage(Path(tmp) / "data" / "state.db") as s:
                self.assertFalse(s.has_match(GUID_A))

    def info_routes(self, **replays):
        return {
            f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/{guid}": {
                "replays": [{"url": url, "md5": md5, "create_time": 1}]
            }
            for guid, (url, md5) in replays.items()
        }

    def no_url_profile(self):
        return {
            "replays": [
                {"link": GUID_B, "create_time": 1700000200, "attributes": {"map_title": "m"}},
                {"link": GUID_A, "url": "", "create_time": 1700000100,
                 "attributes": {"map_title": "m"}},
            ]
        }

    def test_missing_urls_resolved_via_playerinfo_with_md5_check(self):
        info = self.info_routes(**{GUID_A: (URL_A, md5_of(BODY_A)), GUID_B: (URL_B, md5_of(BODY_B))})
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, urlopen = self.run_cli(
                tmp, self.ROUTES, profile=self.no_url_profile(), info=info
            )
            self.assertEqual(code, 0, err)
            self.assertIn("완료: 다운로드 2건, 중복 건너뜀 0건, 실패 0건", out)
            self.assertEqual([c[0] for c in urlopen.calls], [URL_B, URL_A])
            with Storage(Path(tmp) / "data" / "state.db") as s:
                self.assertTrue(s.has_match(GUID_A) and s.has_match(GUID_B))
            conn = sqlite3.connect(Path(tmp) / "data" / "state.db")
            row = conn.execute("SELECT url, md5 FROM replays WHERE match_id = ?", (GUID_A,)).fetchone()
            conn.close()
            self.assertEqual(row, (URL_A, md5_of(BODY_A)))

    def test_playerinfo_md5_mismatch_is_a_failure(self):
        info = self.info_routes(**{GUID_A: (URL_A, "0" * 32), GUID_B: (URL_B, md5_of(BODY_B))})
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, _ = self.run_cli(
                tmp, self.ROUTES, profile=self.no_url_profile(), info=info
            )
            self.assertEqual(code, 1)
            self.assertIn("다운로드 1건, 중복 건너뜀 0건, 실패 1건", out)

    def test_already_downloaded_matches_never_call_playerinfo(self):
        info = self.info_routes(**{GUID_A: (URL_A, md5_of(BODY_A)), GUID_B: (URL_B, md5_of(BODY_B))})
        with tempfile.TemporaryDirectory() as tmp:
            with Storage(Path(tmp) / "data" / "state.db") as s:
                s.record_download(GUID_A)
            with mock.patch.object(
                cli.client, "fetch_match_info", wraps=cli.client.fetch_match_info
            ) as fetch:
                code, out, err, urlopen = self.run_cli(
                    tmp, self.ROUTES, profile=self.no_url_profile(), info=info
                )
            self.assertEqual(code, 0, err)
            self.assertIn("다운로드 1건, 중복 건너뜀 1건, 실패 0건", out)
            self.assertEqual([c.args[1] for c in fetch.call_args_list], [GUID_B])
            self.assertEqual(
                [u for u in self.api_urls if "playerinfo" in u],
                [f"{BASE}/web-api/v1/matchmaker-gameinfo-playerinfo/{GUID_B}"],
            )

            code, out, _, urlopen = self.run_cli(
                tmp, self.ROUTES, profile=self.no_url_profile(), info=info
            )
            self.assertIn("다운로드 0건, 중복 건너뜀 2건, 실패 0건", out)
            self.assertEqual([u for u in self.api_urls if "playerinfo" in u], [])
            self.assertEqual(urlopen.calls, [])

    def test_entries_with_url_do_not_call_playerinfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, _, _ = self.run_cli(tmp, self.ROUTES)
        self.assertEqual(code, 0)
        self.assertEqual([u for u in self.api_urls if "playerinfo" in u], [])

    def test_playerinfo_failure_warns_and_skips_without_failing(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, urlopen = self.run_cli(
                tmp, self.ROUTES, profile=self.no_url_profile(), info={}
            )
            self.assertEqual(code, 0)
            self.assertIn("경고", err)
            self.assertIn("완료: 다운로드 0건, 중복 건너뜀 0건, 실패 0건", out)
            self.assertIn("URL 없음 2건", out)
            self.assertEqual(urlopen.calls, [])
            with Storage(Path(tmp) / "data" / "state.db") as s:
                self.assertFalse(s.has_match(GUID_A))

    def test_toon_is_sanitized_for_directory(self):
        profile = {"replays": [_replay(GUID_A, URL_A, 1, md5_of(BODY_A))]}
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            url = (
                f"{BASE}/web-api/v2/aurora-profile-by-toon/a%3Cb%3E/30?request_flags=scr_profile"
            )
            api = FakeProfileApi(profile, url)
            with api.patch(), mock.patch("urllib.request.urlopen", fake_urlopen({URL_A: BODY_A})), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main([
                    "download", "--toon", "a<b>", "--port", "50123",
                    "--out", str(Path(tmp) / "r"), "--db", str(Path(tmp) / "s.db"),
                ])
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(os.listdir(Path(tmp) / "r"), ["a_b_"])

    def test_no_replays(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _, urlopen = self.run_cli(tmp, {}, profile={"replays": []})
            self.assertEqual(code, 0)
            self.assertIn("완료: 다운로드 0건, 중복 건너뜀 0건, 실패 0건", out)
            self.assertEqual(urlopen.calls, [])

    def test_invalid_limit_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err, _ = self.run_cli(tmp, {}, ["--limit", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--limit", err)

    def test_player_not_found_exits_1(self):
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeProfileApi({})
            with api.patch(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main([
                    "download", "--toon", "ghost", "--port", "50123",
                    "--out", str(Path(tmp) / "r"), "--db", str(Path(tmp) / "s.db"),
                ])
        self.assertEqual(code, 1)
        self.assertIn("오류", err.getvalue())

    def test_defaults(self):
        args = cli.build_parser().parse_args(["download", "--toon", "x"])
        self.assertEqual(
            (args.gateway, args.limit, args.out, args.timeout, args.port),
            (30, 10, "./replays", 30.0, None),
        )
        self.assertEqual(Path(args.db), Path("data") / "state.db")


class MinDurationDownloadTests(unittest.TestCase):
    SHORT = make_rep(2000)  # 84.0s
    LONG = make_rep(5000, b"reRS")  # 210.0s
    RAW = BODY_C  # not a recognizable .rep -> kept (fail open)
    BODIES = {URL_A: SHORT, URL_B: LONG, URL_C: RAW}
    PROFILE = {
        "replays": [
            _replay(GUID_C, URL_C, 1700000300, md5_of(RAW)),
            _replay(GUID_B, URL_B, 1700000200, md5_of(LONG)),
            _replay(GUID_A, URL_A, 1700000100, md5_of(SHORT)),
        ]
    }

    run_cli = DownloadCliTests.run_cli
    rep_files = DownloadCliTests.rep_files

    def run_min(self, tmp, *extra):
        return self.run_cli(tmp, self.BODIES, extra=extra, profile=self.PROFILE)

    def test_short_replay_deleted_recorded_and_not_redownloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, urlopen = self.run_min(tmp, "--min-duration", "180")
            self.assertEqual(code, 0, err)
            self.assertIn(f"건너뜀(짧은 경기 1분 24초): 매치 {GUID_A}", out)
            self.assertIn("완료: 다운로드 2건, 중복 건너뜀 0건, 실패 0건, 짧은 경기 건너뜀 1건", out)
            self.assertEqual(len(urlopen.calls), 3)
            names = self.rep_files(tmp)
            self.assertEqual(len(names), 2)
            self.assertFalse(any(n.endswith("AAAAAAAA.rep") for n in names))
            self.assertFalse(any(n.endswith(".part") for n in names))
            conn = sqlite3.connect(Path(tmp) / "data" / "state.db")
            rows = dict(conn.execute("SELECT match_id, file_path FROM replays").fetchall())
            conn.close()
            self.assertEqual(set(rows), {GUID_A, GUID_B, GUID_C})
            self.assertIsNone(rows[GUID_A])
            self.assertTrue(Path(rows[GUID_B]).is_file())
            self.assertEqual(Path(rows[GUID_B]).read_bytes(), self.LONG)
            self.assertTrue(Path(rows[GUID_C]).is_file())

            code, out, err, urlopen = self.run_min(tmp, "--min-duration", "180")
            self.assertEqual(code, 0, err)
            self.assertIn("완료: 다운로드 0건, 중복 건너뜀 3건, 실패 0건", out)
            self.assertNotIn("짧은 경기", out)
            self.assertEqual(urlopen.calls, [])
            self.assertEqual(len(self.rep_files(tmp)), 2)

    def test_disabled_by_default_keeps_short_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, _ = self.run_min(tmp)
            self.assertEqual(code, 0, err)
            self.assertIn("완료: 다운로드 3건, 중복 건너뜀 0건, 실패 0건", out)
            self.assertNotIn("짧은 경기", out)
            self.assertEqual(len(self.rep_files(tmp)), 3)

    def test_exact_threshold_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, _ = self.run_min(tmp, "--min-duration", "84")
            self.assertEqual(code, 0, err)
            self.assertNotIn("짧은 경기", out)
            self.assertEqual(len(self.rep_files(tmp)), 3)

    def test_negative_min_duration_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err, urlopen = self.run_min(tmp, "--min-duration", "-1")
            self.assertEqual(code, 1)
            self.assertIn("오류: --min-duration은 0 이상이어야 합니다.", err)
            self.assertEqual(urlopen.calls, [])
            self.assertEqual(self.api_urls, [])

    def test_defaults(self):
        args = cli.build_parser().parse_args(["download", "--toon", "x"])
        self.assertEqual(args.min_duration, 0.0)


if __name__ == "__main__":
    unittest.main()
