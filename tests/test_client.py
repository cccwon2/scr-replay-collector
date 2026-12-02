import contextlib
import io
import os
import socket
import sys
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from scr_collector import cli, client  # noqa: E402

TASKLIST = (
    '"StarCraft.exe","1234","Console","1","250,000 K"\r\n'
    '"StarCraft.exe","5678","Console","1","10,000 K"\r\n'
)
TASKLIST_NONE = "INFO: No tasks are running which match the specified criteria.\r\n"
NETSTAT = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       900
  TCP    127.0.0.1:50123        0.0.0.0:0              LISTENING       1234
  TCP    127.0.0.1:50999        0.0.0.0:0              LISTENING       4321
  TCP    127.0.0.1:50124        0.0.0.0:0              LISTENING       5678
  TCP    0.0.0.0:6112           0.0.0.0:0              LISTENING       1234
  TCP    127.0.0.1:50123        127.0.0.1:60000        ESTABLISHED     1234
  TCP    [::1]:50200            [::]:0                 LISTENING       1234
"""
GATEWAY_JSON = (
    b'{"45": {"is_official": true, "name": "Asia", "online_users": 507, "region": "asia"},'
    b' "30": {"is_official": true, "name": "Korea", "online_users": 16596, "region": "kr"},'
    b' "10": {"is_official": true, "name": "U.S. West", "online_users": 501, "region": "usw"},'
    b' "11": {"is_official": true, "name": "U.S. East", "online_users": 62, "region": "use"},'
    b' "20": {"is_official": true, "name": "Europe", "online_users": 167, "region": "eu"}}'
)
GATEWAY_LIST_JSON = (
    b'[{"gateway_id": 20, "name": "Korea", "users_online": 3000},'
    b' {"gateway_id": 10, "name": "U.S. West", "users_online": 1500}]'
)


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ParsingTests(unittest.TestCase):
    def test_tasklist_pids(self):
        self.assertEqual(client.parse_tasklist_pids(TASKLIST), {1234, 5678})

    def test_tasklist_no_process(self):
        self.assertEqual(client.parse_tasklist_pids(TASKLIST_NONE), set())

    def test_netstat_ports_filters_state_host_and_pid(self):
        self.assertEqual(client.parse_netstat_ports(NETSTAT, {1234, 5678}), [50123, 50124])
        self.assertEqual(client.parse_netstat_ports(NETSTAT, {9999}), [])

    def test_parse_gateway_ok(self):
        data = client.parse_gateway_response(GATEWAY_JSON)
        self.assertEqual(len(data), 5)
        self.assertEqual(data["30"]["name"], "Korea")

    def test_parse_gateway_invalid_json(self):
        with self.assertRaises(client.GatewayResponseError):
            client.parse_gateway_response(b"<html>not json</html>")

    def test_parse_gateway_unexpected_type(self):
        with self.assertRaises(client.GatewayResponseError):
            client.parse_gateway_response(b"123")

    def test_gateway_entries_inject_id_and_sort_numerically(self):
        entries = client._gateway_entries(client.parse_gateway_response(GATEWAY_JSON))
        self.assertEqual([e["gateway_id"] for e in entries], ["10", "11", "20", "30", "45"])
        self.assertEqual(entries[3]["name"], "Korea")

    def test_gateway_entries_keep_existing_id(self):
        entries = client._gateway_entries({"1": {"gateway_id": 99, "name": "X"}})
        self.assertEqual(entries[0]["gateway_id"], 99)

    def test_summarize_dict_of_dicts(self):
        summary = client.summarize_gateway(client.parse_gateway_response(GATEWAY_JSON))
        lines = summary.splitlines()
        self.assertEqual(lines[0], "게이트웨이 수: 5")
        self.assertEqual(lines[1], "- U.S. West (id=10, region=usw): online_users=501")
        self.assertEqual(lines[4], "- Korea (id=30, region=kr): online_users=16596")
        self.assertEqual(lines[5], "- Asia (id=45, region=asia): online_users=507")

    def test_summarize_list_fallback(self):
        summary = client.summarize_gateway(client.parse_gateway_response(GATEWAY_LIST_JSON))
        lines = summary.splitlines()
        self.assertEqual(lines[0], "게이트웨이 수: 2")
        self.assertEqual(lines[1], "- U.S. West (id=10): users_online=1500")
        self.assertEqual(lines[2], "- Korea (id=20): users_online=3000")


class FindPortsTests(unittest.TestCase):
    def test_find_candidates(self):
        with mock.patch.object(client, "_run", side_effect=[TASKLIST, NETSTAT]):
            self.assertEqual(client.find_candidate_ports(), [50123, 50124])

    def test_no_process(self):
        with mock.patch.object(client, "_run", return_value=TASKLIST_NONE):
            with self.assertRaises(client.ProcessNotFoundError):
                client.find_candidate_ports()

    def test_run_uses_errors_replace(self):
        completed = mock.Mock(stdout="out")
        with mock.patch("subprocess.run", return_value=completed) as m:
            self.assertEqual(client._run(["tasklist"]), "out")
        self.assertEqual(m.call_args[1]["errors"], "replace")
        self.assertTrue(m.call_args[1]["text"])

    def test_run_wraps_os_error(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("tasklist")):
            with self.assertRaises(client.ScrClientError):
                client.find_candidate_ports()


class FetchGatewayTests(unittest.TestCase):
    def patch_opener(self, **kwargs):
        opener = mock.Mock()
        opener.open = mock.Mock(**kwargs)
        return opener, mock.patch("urllib.request.build_opener", return_value=opener)

    def test_fetch_ok_uses_confirmed_path_first(self):
        opener, patcher = self.patch_opener(return_value=FakeResponse(GATEWAY_JSON))
        with patcher:
            data = client.fetch_gateway(50123)
        self.assertEqual(len(data), 5)
        self.assertEqual(
            opener.open.call_args[0][0], "http://127.0.0.1:50123/web-api/v1/gateway"
        )
        self.assertEqual(opener.open.call_args[1]["timeout"], client.PROBE_TIMEOUT)

    def test_proxy_is_bypassed(self):
        opener, patcher = self.patch_opener(return_value=FakeResponse(GATEWAY_JSON))
        with patcher as build_opener:
            client.fetch_gateway(50123)
        (handler,) = build_opener.call_args[0]
        self.assertIsInstance(handler, urllib.request.ProxyHandler)
        self.assertEqual(handler.proxies, {})

    def test_urlopen_is_not_used(self):
        opener, patcher = self.patch_opener(return_value=FakeResponse(GATEWAY_JSON))
        with patcher, mock.patch("urllib.request.urlopen") as urlopen:
            client.fetch_gateway(50123)
        urlopen.assert_not_called()

    def test_timeout(self):
        _, patcher = self.patch_opener(side_effect=socket.timeout("timed out"))
        with patcher:
            with self.assertRaises(client.GatewayRequestError):
                client.fetch_gateway(50123)

    def test_connection_refused(self):
        _, patcher = self.patch_opener(
            side_effect=urllib.error.URLError(ConnectionRefusedError())
        )
        with patcher:
            with self.assertRaises(client.GatewayRequestError):
                client.fetch_gateway(50123)

    def test_invalid_json(self):
        _, patcher = self.patch_opener(return_value=FakeResponse(b"nope"))
        with patcher:
            with self.assertRaises(client.GatewayResponseError):
                client.fetch_gateway(50123)

    def test_http_404_falls_back_to_legacy_path(self):
        not_found = urllib.error.HTTPError("u", 404, "nf", {}, None)
        opener, patcher = self.patch_opener(
            side_effect=[not_found, FakeResponse(GATEWAY_JSON)]
        )
        with patcher:
            client.fetch_gateway(50123)
        urls = [c[0][0] for c in opener.open.call_args_list]
        self.assertEqual(
            urls,
            [
                "http://127.0.0.1:50123/web-api/v1/gateway",
                "http://127.0.0.1:50123/v1/gateway",
            ],
        )


class DetectPortTests(unittest.TestCase):
    def test_probes_multiple_candidates(self):
        def fake_fetch(port, timeout=2.0):
            if port == 50123:
                raise client.GatewayRequestError("timeout")
            return [{"name": "Korea"}]

        with mock.patch.object(client, "find_candidate_ports", return_value=[50123, 50124]), \
                mock.patch.object(client, "fetch_gateway", side_effect=fake_fetch):
            port, data = client.detect_port()
        self.assertEqual(port, 50124)
        self.assertEqual(data, [{"name": "Korea"}])

    def test_no_candidates(self):
        with mock.patch.object(client, "find_candidate_ports", return_value=[]):
            with self.assertRaises(client.PortNotFoundError):
                client.detect_port()

    def test_all_candidates_fail(self):
        with mock.patch.object(client, "find_candidate_ports", return_value=[1, 2]), \
                mock.patch.object(client, "fetch_gateway", side_effect=client.GatewayRequestError("x")):
            with self.assertRaises(client.PortNotFoundError):
                client.detect_port()


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_check_success(self):
        with mock.patch.object(client, "detect_port", return_value=(50123, [{"name": "Korea"}])):
            code, out, _ = self.run_cli(["check"])
        self.assertEqual(code, 0)
        self.assertIn("감지된 포트: 50123", out)

    def test_check_manual_port(self):
        with mock.patch.object(client, "fetch_gateway", return_value=[{"name": "Korea"}]) as m:
            code, out, _ = self.run_cli(["check", "--port", "4000"])
        self.assertEqual(code, 0)
        self.assertEqual(m.call_args[0][0], 4000)
        self.assertIn("4000", out)

    def test_check_no_process_exits_1(self):
        with mock.patch.object(client, "detect_port", side_effect=client.ProcessNotFoundError("x")):
            code, out, err = self.run_cli(["check"])
        self.assertEqual(code, 1)
        self.assertIn("StarCraft.exe", err)
        self.assertEqual(out, "")

    def test_check_no_port_exits_1(self):
        with mock.patch.object(client, "detect_port", side_effect=client.PortNotFoundError("포트 없음")):
            code, _, err = self.run_cli(["check"])
        self.assertEqual(code, 1)
        self.assertIn("포트 없음", err)

    def test_check_manual_port_timeout_exits_1(self):
        with mock.patch.object(client, "fetch_gateway", side_effect=client.GatewayRequestError("timeout")):
            code, _, err = self.run_cli(["check", "--port", "4000"])
        self.assertEqual(code, 1)
        self.assertIn("오류", err)


if __name__ == "__main__":
    unittest.main()
