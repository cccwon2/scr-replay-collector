import contextlib
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from scr_collector import cli, client, config, watcher  # noqa: E402
from scr_collector.storage import Storage  # noqa: E402
from test_download import GCS, _replay, fake_urlopen, md5_of  # noqa: E402
from test_replay import make_rep  # noqa: E402


def write_config(tmp, content):
    path = Path(tmp) / "targets.json"
    path.write_text(content, encoding="utf-8")
    return path


class LoadTargetsTests(unittest.TestCase):
    def load(self, content):
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            targets = config.load_targets(write_config(tmp, content), warn=warnings.append)
        return targets, warnings

    def test_valid(self):
        targets, warnings = self.load(
            '{"targets": [{"toon": "PlutoV2.0", "gateway": 10, "limit": 3},'
            ' {"toon": "PurpleWaAIIDE26", "gateway": 30, "limit": 10}]}'
        )
        self.assertEqual(
            targets,
            [config.Target("PlutoV2.0", 10, 3), config.Target("PurpleWaAIIDE26", 30, 10)],
        )
        self.assertEqual(warnings, [])

    def test_defaults(self):
        targets, _ = self.load('{"targets": [{"toon": "PurpleWaAIIDE26"}]}')
        self.assertEqual(targets, [config.Target("PurpleWaAIIDE26", 30, 10)])

    def test_toon_is_stripped_and_bom_tolerated(self):
        targets, _ = self.load('\ufeff{"targets": [{"toon": "  abc  "}]}')
        self.assertEqual(targets[0].toon, "abc")

    def test_example_file_in_repo_is_valid(self):
        example = Path(__file__).resolve().parent.parent / "targets.example.json"
        self.assertEqual(
            config.load_targets(example),
            [config.Target("PlutoV2.0", 30, 10), config.Target("PurpleWaAIIDE26", 30, 10)],
        )

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(config.ConfigError) as ctx:
                config.load_targets(Path(tmp) / "nope.json")
        self.assertIn("찾을 수 없습니다", str(ctx.exception))

    def test_bad_json(self):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load('{"targets": [')
        self.assertIn("JSON", str(ctx.exception))

    def test_missing_or_wrong_targets_key(self):
        for content in ("{}", "[]", '{"targets": "x"}', "null"):
            with self.subTest(content=content), self.assertRaises(config.ConfigError):
                self.load(content)

    def test_empty_targets(self):
        with self.assertRaises(config.ConfigError) as ctx:
            self.load('{"targets": []}')
        self.assertIn("유효한 추적 대상이 없습니다", str(ctx.exception))

    def test_all_invalid_targets(self):
        content = (
            '{"targets": [{"toon": ""}, {"toon": "   "}, {"gateway": 30}, "str",'
            ' {"toon": "a", "gateway": 0}, {"toon": "b", "gateway": "30"},'
            ' {"toon": "c", "gateway": true}, {"toon": "d", "limit": 0},'
            ' {"toon": "e", "limit": -1}, {"toon": "f", "limit": 2.5}]}'
        )
        with self.assertRaises(config.ConfigError):
            self.load(content)

    def test_invalid_entries_skipped_with_warning(self):
        targets, warnings = self.load(
            '{"targets": [{"toon": ""}, {"toon": "ok"}, {"toon": "bad", "limit": 0}]}'
        )
        self.assertEqual([t.toon for t in targets], ["ok"])
        self.assertEqual(len(warnings), 2)
        self.assertIn("targets[0]", warnings[0])
        self.assertIn("bad", warnings[1])

    def test_duplicates_skipped(self):
        targets, warnings = self.load(
            '{"targets": [{"toon": "A"}, {"toon": "a"}, {"toon": "A", "gateway": 10}]}'
        )
        self.assertEqual([(t.toon, t.gateway) for t in targets], [("A", 30), ("A", 10)])
        self.assertEqual(len(warnings), 1)


def guid_for(toon, n):
    return f"MM-{toon.upper()[:4]}{n:04d}-EE40-11F1-8309-FA167BDDA520"


def url_for(toon, n):
    return f"{GCS}/2026/05/{toon}-{n}.replay"


def body_for(toon, n):
    return f"body-{toon}-{n}".encode() * 50


class FakeApi:
    """Stand-in for the local SC:R API and the replay storage."""

    def __init__(self, replays_per_toon=2):
        self.replays_per_toon = replays_per_toon
        self.errors = {}  # toon -> exception raised by the profile request
        self.profile_calls = []  # (port, toon, gateway)

    def fetch_aurora_profile(self, port, toon, gateway=30, request_flags="scr_profile", timeout=0):
        self.profile_calls.append((port, toon, gateway))
        if toon in self.errors:
            raise self.errors[toon]
        return {
            "replays": [
                _replay(guid_for(toon, n), url_for(toon, n), 1700000000 + n, md5_of(body_for(toon, n)))
                for n in range(1, self.replays_per_toon + 1)
            ]
        }

    def routes(self, toons):
        return {
            url_for(t, n): body_for(t, n)
            for t in toons
            for n in range(1, self.replays_per_toon + 1)
        }

    @property
    def ports_used(self):
        return [call[0] for call in self.profile_calls]


class WatchTestBase(unittest.TestCase):
    TOONS = ("alpha", "beta", "gamma")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.api = FakeApi()
        self.sleep = mock.Mock()
        self.urlopen = fake_urlopen(self.api.routes(self.TOONS))
        patches = [
            mock.patch("scr_collector.client.fetch_aurora_profile", self.api.fetch_aurora_profile),
            mock.patch("urllib.request.urlopen", self.urlopen),
            mock.patch("time.sleep", self.sleep),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def write_targets(self, toons=None):
        entries = ", ".join(f'{{"toon": "{t}"}}' for t in (toons or self.TOONS))
        return write_config(self.tmp, f'{{"targets": [{entries}]}}')

    def run_watch(self, *extra, targets=None):
        cfg = self.write_targets(targets)
        argv = [
            "watch", "--config", str(cfg),
            "--out", str(self.tmp / "replays"), "--db", str(self.tmp / "data" / "state.db"),
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def rep_files(self, toon):
        return sorted(p.name for p in (self.tmp / "replays" / toon).glob("*.rep"))


class WatchOnceTests(WatchTestBase):
    def test_all_targets_succeed_exit_0(self):
        code, out, err = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 0, err)
        self.assertRegex(
            out,
            r"\[\d\d:\d\d:\d\d\] 라운드 완료: 대상 3명, 신규 다운로드 6건, 중복 0건, 실패 0건",
        )
        for toon in self.TOONS:
            self.assertEqual(len(self.rep_files(toon)), 2)
        self.assertEqual(self.api.ports_used, [50123] * 3)
        with Storage(self.tmp / "data" / "state.db") as storage:
            self.assertTrue(storage.has_match(guid_for("beta", 1)))

    def test_per_target_error_isolation_exit_1(self):
        self.api.errors["beta"] = client.PlayerNotFoundError("플레이어 'beta'을(를) 찾을 수 없습니다.", status=404)
        code, out, err = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 1)
        self.assertIn("대상 3명, 신규 다운로드 4건, 중복 0건, 실패 1건", out)
        self.assertIn("beta", err)
        self.assertEqual(len(self.rep_files("alpha")), 2)
        self.assertEqual(len(self.rep_files("gamma")), 2)
        self.assertEqual(self.rep_files("beta"), [])

    def test_timeout_on_one_target_does_not_stop_others(self):
        self.api.errors["alpha"] = client.ApiRequestError("연결 실패 또는 시간 초과 (x): timed out")
        code, out, err = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 1)
        self.assertIn("실패 1건", out)
        self.assertIn("alpha", err)
        self.assertEqual(len(self.rep_files("gamma")), 2)

    def test_download_failure_counts_and_exit_1_then_retry_succeeds(self):
        self.urlopen = fake_urlopen({k: v for k, v in self.api.routes(self.TOONS).items() if k != url_for("beta", 2)})
        with mock.patch("urllib.request.urlopen", self.urlopen):
            code, out, err = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 1)
        self.assertIn("신규 다운로드 5건, 중복 0건, 실패 1건", out)
        self.assertIn(guid_for("beta", 2), err)

        code, out, _ = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 0)
        self.assertIn("신규 다운로드 1건, 중복 5건, 실패 0건", out)

    def test_rerun_reports_only_duplicates(self):
        self.run_watch("--once", "--port", "50123")
        code, out, _ = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 0)
        self.assertIn("신규 다운로드 0건, 중복 6건, 실패 0건", out)

    def test_delay_between_targets_only(self):
        self.run_watch("--once", "--port", "50123", "--delay", "2.5")
        self.assertEqual(self.sleep.call_args_list, [mock.call(2.5), mock.call(2.5)])

    def test_zero_delay_does_not_sleep(self):
        self.run_watch("--once", "--port", "50123", "--delay", "0")
        self.sleep.assert_not_called()

    def test_once_detects_port_when_not_fixed(self):
        with mock.patch("scr_collector.client.detect_port", return_value=(60001, {})) as detect:
            code, _, err = self.run_watch("--once")
        self.assertEqual(code, 0, err)
        detect.assert_called_once()
        self.assertEqual(set(self.api.ports_used), {60001})

    def test_once_exits_1_when_starcraft_not_running(self):
        with mock.patch("scr_collector.client.detect_port", side_effect=client.ProcessNotFoundError()):
            code, _, err = self.run_watch("--once")
        self.assertEqual(code, 1)
        self.assertIn("StarCraft.exe가 실행 중이지 않습니다", err)
        self.assertEqual(self.api.profile_calls, [])

    def test_missing_config_exits_1(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["watch", "--once", "--config", str(self.tmp / "none.json")])
        self.assertEqual(code, 1)
        self.assertIn("오류: 설정 파일을 찾을 수 없습니다", err.getvalue())

    def test_invalid_interval_and_delay(self):
        for flag, value, needle in (
            ("--interval", "0", "--interval"),
            ("--interval", "-5", "--interval"),
            ("--delay", "-1", "--delay"),
        ):
            with self.subTest(flag=flag, value=value):
                code, _, err = self.run_watch("--once", "--port", "50123", flag, value)
                self.assertEqual(code, 1)
                self.assertIn(needle, err)
        self.assertEqual(self.api.profile_calls, [])

    def test_defaults(self):
        args = cli.build_parser().parse_args(["watch"])
        self.assertEqual(
            (args.config, args.interval, args.delay, args.once, args.out, args.port, args.timeout),
            ("targets.json", 300.0, 1.0, False, "./replays", None, 30.0),
        )
        self.assertEqual(Path(args.db), Path("data") / "state.db")


class MinDurationWatchTests(WatchTestBase):
    TOONS = ("alpha",)
    BODIES = {
        1: make_rep(2000),  # 84.0s -> skipped
        2: make_rep(5000),  # 210.0s -> kept
        3: b"not-a-replay" * 50,  # unparseable -> kept
    }

    def setUp(self):
        super().setUp()
        profile = {
            "replays": [
                _replay(guid_for("alpha", n), url_for("alpha", n), 1700000000 + n, md5_of(body))
                for n, body in self.BODIES.items()
            ]
        }
        urlopen = fake_urlopen({url_for("alpha", n): body for n, body in self.BODIES.items()})
        patches = [
            mock.patch("scr_collector.client.fetch_aurora_profile", lambda *a, **k: profile),
            mock.patch("urllib.request.urlopen", urlopen),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.urlopen = urlopen

    def test_short_skipped_recorded_and_not_redownloaded(self):
        code, out, err = self.run_watch("--once", "--port", "50123", "--min-duration", "180")
        self.assertEqual(code, 0, err)
        self.assertIn(f"건너뜀(짧은 경기 1분 24초): 매치 {guid_for('alpha', 1)}", out)
        self.assertRegex(
            out,
            r"\[\d\d:\d\d:\d\d\] 라운드 완료: 대상 1명, 신규 다운로드 2건, 중복 0건, 실패 0건, "
            r"짧은 경기 건너뜀 1건",
        )
        names = self.rep_files("alpha")
        self.assertEqual(len(names), 2)
        self.assertFalse(any(n.endswith(f"{guid_for('alpha', 1)[3:11]}.rep") for n in names))
        with Storage(self.tmp / "data" / "state.db") as storage:
            for n in self.BODIES:
                self.assertTrue(storage.has_match(guid_for("alpha", n)))
        self.assertEqual(len(self.urlopen.calls), 3)

        code, out, err = self.run_watch("--once", "--port", "50123", "--min-duration", "180")
        self.assertEqual(code, 0, err)
        self.assertIn("신규 다운로드 0건, 중복 3건, 실패 0건", out)
        self.assertNotIn("짧은 경기", out)
        self.assertEqual(len(self.urlopen.calls), 3)

    def test_summary_unchanged_when_disabled(self):
        code, out, err = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"신규 다운로드 3건, 중복 0건, 실패 0건$")
        self.assertEqual(len(self.rep_files("alpha")), 3)

    def test_negative_min_duration_exits_1(self):
        code, _, err = self.run_watch("--once", "--port", "50123", "--min-duration", "-1")
        self.assertEqual(code, 1)
        self.assertIn("오류: --min-duration은 0 이상이어야 합니다.", err)
        self.assertEqual(self.urlopen.calls, [])

    def test_defaults(self):
        args = cli.build_parser().parse_args(["watch"])
        self.assertEqual(args.min_duration, 0.0)


class WatchLoopTests(WatchTestBase):
    def interrupt_after(self, interval_sleeps):
        self.sleep.side_effect = [None] * interval_sleeps + [KeyboardInterrupt()]

    def test_multiple_rounds_then_ctrl_c_exits_0(self):
        self.interrupt_after(2)
        code, out, err = self.run_watch("--port", "50123", "--interval", "60", "--delay", "0")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("라운드 완료"), 3)
        self.assertIn("신규 다운로드 6건, 중복 0건, 실패 0건", out)
        self.assertIn("신규 다운로드 0건, 중복 6건, 실패 0건", out)
        self.assertTrue(out.rstrip().endswith("추적을 종료합니다."))
        self.assertEqual(self.sleep.call_args_list, [mock.call(60.0)] * 3)

    def test_ctrl_c_during_round_exits_0(self):
        self.sleep.side_effect = KeyboardInterrupt()
        code, out, _ = self.run_watch("--port", "50123", "--delay", "1")
        self.assertEqual(code, 0)
        self.assertIn("추적을 종료합니다.", out)

    def test_failed_round_does_not_stop_loop(self):
        self.api.errors["alpha"] = client.PlayerNotFoundError("없음", status=404)
        self.interrupt_after(1)
        code, out, _ = self.run_watch("--port", "50123", "--delay", "0")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("라운드 완료"), 2)
        self.assertEqual(out.count("실패 1건"), 2)

    def test_port_redetected_after_starcraft_not_running_and_after_connection_loss(self):
        detect = mock.Mock(
            side_effect=[
                client.ProcessNotFoundError(),
                (111, {}),
                (222, {}),
            ]
        )
        original = self.api.fetch_aurora_profile

        def flaky(port, toon, **kwargs):
            if port == 111:
                self.api.profile_calls.append((port, toon, kwargs.get("gateway", 30)))
                raise client.ApiRequestError("연결 실패 또는 시간 초과 (x): refused")
            return original(port, toon, **kwargs)

        self.interrupt_after(2)
        with mock.patch("scr_collector.client.detect_port", detect), \
                mock.patch("scr_collector.client.fetch_aurora_profile", flaky):
            code, out, err = self.run_watch("--interval", "30", "--delay", "0")

        self.assertEqual(code, 0, err)
        self.assertEqual(detect.call_count, 3)
        self.assertIn("StarCraft.exe가 실행 중이지 않습니다", err)
        self.assertIn("포트를 다시 찾습니다", err)
        self.assertIn("재시작되었을 수 있어", err)
        self.assertEqual(self.api.ports_used, [111, 111, 111, 222, 222, 222])
        self.assertEqual(out.count("라운드 완료"), 2)
        self.assertIn("대상 3명, 신규 다운로드 0건, 중복 0건, 실패 3건", out)
        self.assertIn("대상 3명, 신규 다운로드 6건, 중복 0건, 실패 0건", out)

    def test_port_detected_once_and_reused_while_healthy(self):
        detect = mock.Mock(return_value=(60001, {}))
        self.interrupt_after(2)
        with mock.patch("scr_collector.client.detect_port", detect):
            code, _, _ = self.run_watch("--delay", "0")
        self.assertEqual(code, 0)
        detect.assert_called_once()

    def test_fixed_port_never_redetected(self):
        self.api.errors["alpha"] = client.ApiRequestError("연결 실패 또는 시간 초과 (x): refused")
        self.interrupt_after(2)
        with mock.patch("scr_collector.client.detect_port") as detect:
            code, _, _ = self.run_watch("--port", "50123", "--delay", "0")
        self.assertEqual(code, 0)
        detect.assert_not_called()
        self.assertEqual(set(self.api.ports_used), {50123})

    def test_other_detection_errors_are_retried(self):
        detect = mock.Mock(side_effect=[client.PortNotFoundError("포트 없음"), (333, {})])
        self.interrupt_after(1)
        with mock.patch("scr_collector.client.detect_port", detect):
            code, out, err = self.run_watch("--delay", "0")
        self.assertEqual(code, 0)
        self.assertIn("포트를 찾지 못했습니다", err)
        self.assertEqual(set(self.api.ports_used), {333})
        self.assertEqual(out.count("라운드 완료"), 1)


class CollectForTargetTests(WatchTestBase):
    def test_returns_counts_and_uses_player_subfolder(self):
        with Storage(self.tmp / "s.db") as storage:
            result = watcher.collect_for_target(
                50123, storage, "alpha", 30, 10, self.tmp / "out", 5.0
            )
            again = watcher.collect_for_target(
                50123, storage, "alpha", 30, 10, self.tmp / "out", 5.0
            )
        self.assertEqual((result.downloaded, result.duplicates, result.failed), (2, 0, 0))
        self.assertEqual((again.downloaded, again.duplicates, again.failed), (0, 2, 0))
        self.assertEqual(len(list((self.tmp / "out" / "alpha").glob("*.rep"))), 2)

    def test_limit_applies(self):
        with Storage(self.tmp / "s.db") as storage:
            result = watcher.collect_for_target(
                50123, storage, "alpha", 30, 1, self.tmp / "out", 5.0
            )
        self.assertEqual(result.downloaded, 1)

    def test_profile_errors_propagate(self):
        self.api.errors["alpha"] = client.PlayerNotFoundError("x", status=404)
        with Storage(self.tmp / "s.db") as storage, self.assertRaises(client.PlayerNotFoundError):
            watcher.collect_for_target(50123, storage, "alpha", 30, 10, self.tmp / "out", 5.0)


class MissingUrlFallbackTests(WatchTestBase):
    """Profile entries without `url` are resolved via fetch_match_info (new matches only)."""

    TOONS = ("alpha", "beta")

    def setUp(self):
        super().setUp()
        original = self.api.fetch_aurora_profile

        def profile_without_urls(port, toon, gateway=30, request_flags="scr_profile", timeout=0):
            profile = original(port, toon, gateway, request_flags, timeout)
            for r in profile["replays"]:
                r["url"] = ""
                r["md5"] = None
            return profile

        self.info_calls = []

        def fake_match_info(port, match_id, timeout=0):
            self.info_calls.append(match_id)
            for toon in self.TOONS:
                for n in range(1, self.api.replays_per_toon + 1):
                    if guid_for(toon, n) == match_id:
                        return {"replays": [
                            {"url": url_for(toon, n), "md5": md5_of(body_for(toon, n))}
                        ]}
            raise client.ApiRequestError("HTTP 404", status=404)

        for p in (
            mock.patch("scr_collector.client.fetch_aurora_profile", profile_without_urls),
            mock.patch("scr_collector.client.fetch_match_info", fake_match_info),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_collect_resolves_missing_urls_and_skips_lookup_for_known_matches(self):
        with Storage(self.tmp / "s.db") as storage:
            storage.record_download(guid_for("alpha", 1))
            result = watcher.collect_for_target(
                50123, storage, "alpha", 30, 10, self.tmp / "out", 5.0
            )
            self.assertEqual((result.downloaded, result.duplicates, result.failed), (1, 1, 0))
            self.assertEqual(self.info_calls, [guid_for("alpha", 2)])

            self.info_calls.clear()
            again = watcher.collect_for_target(
                50123, storage, "alpha", 30, 10, self.tmp / "out", 5.0
            )
            self.assertEqual((again.downloaded, again.duplicates), (0, 2))
            self.assertEqual(self.info_calls, [])
            row = storage._conn.execute(
                "SELECT url, md5 FROM replays WHERE match_id = ?", (guid_for("alpha", 2),)
            ).fetchone()
        self.assertEqual(row, (url_for("alpha", 2), md5_of(body_for("alpha", 2))))

    def test_collect_lookup_failure_skips_without_failing(self):
        with Storage(self.tmp / "s.db") as storage, mock.patch(
            "scr_collector.client.fetch_match_info",
            side_effect=client.ApiRequestError("HTTP 500", status=500),
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                result = watcher.collect_for_target(
                    50123, storage, "alpha", 30, 10, self.tmp / "out", 5.0
                )
        self.assertEqual((result.downloaded, result.no_url, result.failed), (0, 2, 0))
        self.assertIn("경고", err.getvalue())

    def test_watch_once_downloads_via_playerinfo_then_rerun_makes_no_lookups(self):
        code, out, err = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.info_calls), 4)
        self.assertEqual(len(self.rep_files("alpha")) + len(self.rep_files("beta")), 4)

        self.info_calls.clear()
        code, out, err = self.run_watch("--once", "--port", "50123")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.info_calls, [])


class SentinelCreateTimeTests(WatchTestBase):
    """`create_time = 0xFFFFFFFF` is backfilled from playerinfo for new matches only."""

    TOONS = ("alpha",)
    SENTINEL = 4294967295

    def setUp(self):
        super().setUp()
        original = self.api.fetch_aurora_profile
        self.info_time = 1780000000
        self.info_calls = []

        def profile_with_sentinel(port, toon, gateway=30, request_flags="scr_profile", timeout=0):
            profile = original(port, toon, gateway, request_flags, timeout)
            for r in profile["replays"]:
                r["create_time"] = self.SENTINEL
            return profile

        def fake_match_info(port, match_id, timeout=0):
            self.info_calls.append(match_id)
            replay = {"url": url_for("alpha", 1), "create_time": self.info_time}
            return {"replays": [replay]}

        for p in (
            mock.patch("scr_collector.client.fetch_aurora_profile", profile_with_sentinel),
            mock.patch("scr_collector.client.fetch_match_info", fake_match_info),
        ):
            p.start()
            self.addCleanup(p.stop)

    def collect(self, storage):
        return watcher.collect_for_target(50123, storage, "alpha", 30, 10, self.tmp / "out", 5.0)

    def names(self):
        return sorted(p.name for p in (self.tmp / "out" / "alpha").glob("*.rep"))

    def test_create_time_backfilled_from_playerinfo(self):
        with Storage(self.tmp / "s.db") as storage:
            result = self.collect(storage)
            row = storage._conn.execute(
                "SELECT create_time FROM replays WHERE match_id = ?", (guid_for("alpha", 1),)
            ).fetchone()
        self.assertEqual((result.downloaded, result.failed), (2, 0))
        self.assertEqual(len(self.info_calls), 2)
        self.assertEqual(row, (1780000000,))
        self.assertEqual(len(self.names()), 2)
        for name in self.names():
            self.assertTrue(name.startswith("20260528_202640_alpha_"), name)
            self.assertNotIn("21060207", name)

    def test_unknown_when_playerinfo_has_no_valid_time(self):
        self.info_time = self.SENTINEL
        with Storage(self.tmp / "s.db") as storage:
            result = self.collect(storage)
            row = storage._conn.execute(
                "SELECT create_time FROM replays WHERE match_id = ?", (guid_for("alpha", 1),)
            ).fetchone()
        self.assertEqual((result.downloaded, result.failed), (2, 0))
        self.assertEqual(row, (None,))
        for name in self.names():
            self.assertTrue(name.startswith("unknown_alpha_"), name)
            self.assertNotIn("21060207", name)

    def test_unknown_when_playerinfo_lookup_fails_but_download_continues(self):
        err = io.StringIO()
        with Storage(self.tmp / "s.db") as storage, mock.patch(
            "scr_collector.client.fetch_match_info",
            side_effect=client.ApiRequestError("HTTP 500", status=500),
        ), contextlib.redirect_stderr(err):
            result = self.collect(storage)
        self.assertEqual((result.downloaded, result.failed), (2, 0))
        self.assertIn("경고", err.getvalue())
        self.assertTrue(all(n.startswith("unknown_alpha_") for n in self.names()))

    def test_already_downloaded_matches_trigger_no_lookup(self):
        with Storage(self.tmp / "s.db") as storage:
            storage.record_download(guid_for("alpha", 1))
            storage.record_download(guid_for("alpha", 2))
            result = self.collect(storage)
        self.assertEqual((result.downloaded, result.duplicates), (0, 2))
        self.assertEqual(self.info_calls, [])

    def test_valid_create_time_triggers_no_lookup(self):
        with mock.patch(
            "scr_collector.client.fetch_aurora_profile", self.api.fetch_aurora_profile
        ), Storage(self.tmp / "s.db") as storage:
            result = self.collect(storage)
        self.assertEqual(result.downloaded, 2)
        self.assertEqual(self.info_calls, [])


if __name__ == "__main__":
    unittest.main()
