import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "speed-monitor.py"
SPEC = importlib.util.spec_from_file_location("speed_monitor", SCRIPT)
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


class PingTests(unittest.TestCase):
    def test_ping_parses_loss_and_average_latency(self):
        result = subprocess.CompletedProcess(
            args=["ping"],
            returncode=0,
            stdout=(
                "10 packets transmitted, 9 packets received, 10% packet loss\n"
                "round-trip min/avg/max/stddev = 10.0/85.0/100.0/2.0 ms\n"
            ),
            stderr="",
        )
        with patch.object(monitor.subprocess, "run", return_value=result):
            self.assertEqual(
                monitor.ping(),
                {
                    "loss_pct": 10.0,
                    "average_ms": 85.0,
                    "received": 9,
                    "sent": 10,
                },
            )

    def test_ping_rejects_unparseable_command_output(self):
        result = subprocess.CompletedProcess(
            args=["ping"], returncode=2, stdout="bad arguments", stderr=""
        )
        with patch.object(monitor.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "Could not parse ping output"):
                monitor.ping()


class UptimeTests(unittest.TestCase):
    def test_uptime_weights_good_intervals_and_excludes_long_gaps(self):
        samples = [
            {"timestamp": 0, "good": True},
            {"timestamp": 60, "good": False},
            {"timestamp": 600, "good": True},
        ]
        percentage, observed = monitor.uptime(samples, 3600, 660)
        self.assertAlmostEqual(percentage, 40.0)
        self.assertEqual(observed, 300.0)

    def test_uptime_reports_collecting_before_a_complete_interval(self):
        percentage, observed = monitor.uptime(
            [{"timestamp": 100, "good": True}], 3600, 100
        )
        self.assertIsNone(percentage)
        self.assertEqual(observed, 0.0)


class ProbeTests(unittest.TestCase):
    def test_loss_latency_and_router_state_thresholds_mark_probe_degraded(self):
        cases = [
            (
                {"state": "up"},
                {"loss_pct": 10.0, "average_ms": 40.0},
                "packet loss",
            ),
            (
                {"state": "up"},
                {"loss_pct": 0.0, "average_ms": 81.0},
                "average ping",
            ),
            (
                {"state": "down"},
                {"loss_pct": 0.0, "average_ms": 40.0},
                "router connection state",
            ),
        ]
        for connection, ping_result, reason in cases:
            with self.subTest(reason=reason):
                with (
                    patch.object(
                        monitor, "request", return_value=connection
                    ) as request_mock,
                    patch.object(monitor, "ping", return_value=ping_result),
                ):
                    result = monitor.probe("router", 443, "session")
                request_mock.assert_called_once_with(
                    "router",
                    443,
                    "/api/v11/connection/",
                    session_token="session",
                )
                self.assertFalse(result["good"])
                self.assertTrue(any(reason in text for text in result["reasons"]))

    def test_equal_threshold_values_remain_good(self):
        with (
            patch.object(monitor, "request", return_value={"state": "up"}),
            patch.object(
                monitor,
                "ping",
                return_value={"loss_pct": 5.0, "average_ms": 80.0},
            ),
        ):
            result = monitor.probe("router", 443, "session")
        self.assertTrue(result["good"])


class PollTests(unittest.TestCase):
    def _probe_result(self, good):
        return {
            "good": good,
            "state": "up" if good else "up",
            "ping": {
                "loss_pct": 0.0 if good else 20.0,
                "average_ms": 30.0 if good else 100.0,
                "received": 10 if good else 8,
                "sent": 10,
            },
            "reasons": [] if good else ["packet loss is 20.0%"],
        }

    def test_confirms_degradation_and_reports_both_uptime_windows(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "speed-monitor-tmux-script"
            root.mkdir()
            state_path = root / ".speed-monitor-state.json"
            results = [
                self._probe_result(False),
                self._probe_result(True),
                self._probe_result(False),
            ]
            dashboard_reports = []
            environment = {
                "NTFY_TOPIC": "private-topic",
                "MANAGER_DASHBOARD_URL": "http://manager.local:8765",
            }
            with (
                patch.object(monitor, "ROOT", root),
                patch.object(monitor, "STATE_FILE", state_path),
                patch.object(monitor, "open_session", return_value="session"),
                patch.object(monitor, "load_token", return_value="token"),
                patch.object(monitor, "probe", side_effect=results),
                patch.object(monitor, "send_notification") as notify,
                patch.object(
                    monitor, "report_dashboard", side_effect=dashboard_reports.extend
                ),
                patch.object(monitor.time, "time", return_value=1000),
                patch.dict(monitor.os.environ, environment, clear=True),
                patch("builtins.print"),
            ):
                monitor.poll()

            notify.assert_called_once()
            self.assertEqual(
                [(key, color) for key, _value, color in dashboard_reports],
                [("Uptime 24h", "muted"), ("Uptime 7d", "muted")],
            )
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["alert_active"])
            self.assertFalse(saved["samples"][-1]["good"])

    def test_preexisting_alert_is_not_notified_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / ".speed-monitor-state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "alert_active": True,
                        "samples": [{"timestamp": 900, "good": False}],
                    }
                ),
                encoding="utf-8",
            )
            results = [self._probe_result(False)] * 3
            with (
                patch.object(monitor, "ROOT", root),
                patch.object(monitor, "STATE_FILE", state_path),
                patch.object(monitor, "open_session", return_value="session"),
                patch.object(monitor, "load_token", return_value="token"),
                patch.object(monitor, "probe", side_effect=results),
                patch.object(monitor, "send_notification") as notify,
                patch.object(monitor, "report_dashboard"),
                patch.object(monitor.time, "time", return_value=1000),
                patch.dict(
                    monitor.os.environ,
                    {
                        "NTFY_TOPIC": "private-topic",
                        "MANAGER_DASHBOARD_URL": "http://manager.local:8765",
                    },
                    clear=True,
                ),
                patch("builtins.print"),
            ):
                monitor.poll()
            notify.assert_not_called()


    def test_uptime_color_thresholds(self):
        self.assertEqual(monitor.uptime_color(None), "muted")
        self.assertEqual(monitor.uptime_color(100.0), "green")
        self.assertEqual(monitor.uptime_color(98.0), "green")
        self.assertEqual(monitor.uptime_color(97.9), "orange")
        self.assertEqual(monitor.uptime_color(90.0), "orange")
        self.assertEqual(monitor.uptime_color(89.9), "red")


if __name__ == "__main__":
    unittest.main()
