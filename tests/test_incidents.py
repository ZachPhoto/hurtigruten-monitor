import ast
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from incidents import QueryFailure, RunHealth, category, fault_lines, gap_notice, incident
from rounds import summary
from watchdog import assess, coverage_gaps, history_text


class NoState(Exception):
    pass


class LoopTests(unittest.TestCase):
    def loop(self, outcomes, minutes, actions=True):
        # Exercise only the loop, with a virtual clock. No imports from the entry point,
        # no real calls to the monitor, no outbound mail or workflow commands.
        text = (Path(__file__).resolve().parents[1] / "monitor.py").read_text(encoding="utf-8")
        loop = next(f for f in ast.parse(text).body if isinstance(f, ast.FunctionDef) and f.name == "run_loop")
        clock = Mock()
        clock.monotonic.return_value = 0.0
        clock.sleep.side_effect = lambda n: setattr(clock.monotonic, "return_value", clock.monotonic() + n)
        run = Mock(side_effect=outcomes)
        log = Mock()
        env: dict[str, Any] = {"run_once": run, "dt": dt, "BEIJING": dt.timezone.utc,
                               "RunHealth": RunHealth, "StateError": NoState, "time": clock,
                               "os": Mock(environ={}), "random": Mock(), "log": log,
                               "CHECK_INTERVAL_MIN": 5.0, "LOOP_MINUTES": minutes,
                               "IN_ACTIONS": actions, "_mark_relay": Mock(),
                               "service_alert": Mock(return_value=(True, []))}
        env["random"].uniform.return_value = 0
        exec(compile(ast.Module(body=[loop], type_ignores=[]), "isolated-loop", "exec"), env)
        success = env["run_loop"]()
        return success, run.call_count, clock.sleep.call_count, str(log.call_args_list)

    def test_transient_then_complete(self):
        success, count, _, logs = self.loop([False, True], 5)
        self.assertTrue(success)
        self.assertEqual(count, 2)
        self.assertIn("::warning::", logs)
        self.assertIn("异常轮次 1", logs)

    def test_single_boundary_fault_recovers_in_regular_slot(self):
        self.assertEqual(self.loop([True] * 23 + [False, True], 115)[:3], (True, 25, 24))

    def test_cannot_retry_forever(self):
        self.assertEqual(self.loop([True, False, False], 5)[:3], (False, 3, 2))
        self.assertEqual(self.loop([False, False], 5)[:3], (False, 2, 1))

    def test_idle_is_not_recovery(self):
        self.assertTrue(self.loop([None], 10)[0])
        self.assertFalse(self.loop([False, None], 10)[0])

    def test_one_shot_or_local(self):
        self.assertEqual(self.loop([False], 0)[:3], (False, 1, 0))
        self.assertEqual(self.loop([True, False], 5, actions=False)[:3], (False, 2, 1))

    def test_fatal_state_stops_immediately(self):
        success, count, _, logs = self.loop([True, NoState()], 115)
        self.assertFalse(success)
        self.assertEqual(count, 2)
        self.assertIn("状态异常", logs)

    def test_retry_boundaries(self):
        health = RunHealth()
        health.record(True)
        health.record(False)
        self.assertFalse(health.allow_final_retry(7000, 7500, 300, 7200))
        self.assertFalse(health.allow_final_retry(7201, 7200, 300, 6900))
        for reason in ("config", "crash"):
            health.stats = {reason: 1}
            self.assertFalse(health.allow_final_retry(6900, 7200, 300, 6900))
        incident(health.stats, "havila", "rate")
        health.stats.pop("crash")
        self.assertFalse(health.allow_final_retry(6900, 7200, 300, 6900))


class PrivacyTests(unittest.TestCase):
    def test_restricted_summary(self):
        health = RunHealth()
        health.record(False)
        incident(health.stats, "havila", category(QueryFailure("rate")))
        incident(health.stats, "hurtigruten", category(TimeoutError("fixture-sensitive")))
        incident(health.stats, "fixture-sensitive", "rate")
        incident(health.stats, "havila", category(QueryFailure("fixture-sensitive")))
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "summary.md"
            self.assertFalse(health.finish(Mock(), path))
            report = path.read_text(encoding="utf-8")
        self.assertIn("Hurtigruten：超时 1 次", report)
        self.assertIn("Havila：限流 1 次", report)
        self.assertNotIn("fixture-sensitive", report)
        self.assertIn("其他异常", report)
        lines, _ = summary(health.stats, 0, 15)
        self.assertTrue(all(line in lines for line in fault_lines(health.stats)))

    def test_report_failure_does_not_override_status(self):
        health = RunHealth()
        health.record(True)
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(health.finish(Mock(), directory))

    def test_gap_text(self):
        start = dt.datetime(2030, 1, 2, 0, 0, tzinfo=dt.timezone.utc)
        end = (start + dt.timedelta(seconds=3605)).astimezone(dt.timezone(dt.timedelta(hours=8)))
        text = gap_notice(start.isoformat(), end)
        self.assertIn("08:00:00", text)
        self.assertIn("60 分 5 秒", text)


class WorkerHistoryTests(unittest.TestCase):
    now = dt.datetime(2030, 1, 2, tzinfo=dt.timezone.utc)

    def instant(self, minutes):
        return (self.now - dt.timedelta(minutes=minutes)).isoformat()

    def worker(self, start, end):
        return {"event": "schedule", "head_branch": "main", "status": "completed",
                "conclusion": "success", "updated_at": self.instant(1),
                "jobs": [{"steps": [{"name": "Run monitor", "started_at": self.instant(start),
                                     "completed_at": self.instant(end), "conclusion": "success"}]}]}

    def test_steps_not_queued_or_postprocessing(self):
        history = [self.worker(100, 80), self.worker(20, 10),
                   {"head_branch": "main", "event": "workflow_dispatch", "status": "completed",
                    "inputs": {"mode": "test-notify"}}]
        gaps, known = coverage_gaps(history, self.now)
        self.assertTrue(known)
        self.assertEqual(gaps[0][1] - gaps[0][0], dt.timedelta(hours=1))
        self.assertIn("60分0秒", history_text(history, self.now))
        self.assertEqual(assess([history[0]], self.now)[0], 1)

    def test_missing_evidence(self):
        history = [self.worker(90, 80), self.worker(20, 10),
                   {"head_branch": "main", "event": "workflow_dispatch", "status": "completed",
                    "created_at": self.instant(70), "updated_at": self.instant(30)}]
        self.assertEqual(coverage_gaps(history, self.now), ([], False))

    def test_overlap(self):
        history = [self.worker(90, 10), self.worker(80, 20)]
        self.assertEqual(coverage_gaps(history, self.now), ([], True))

    def test_relay_failure(self):
        row = self.worker(90, 10)
        row["conclusion"] = "failure"
        row["jobs"][0]["steps"].append({"name": "Relay next run", "conclusion": "failure"})
        code, message = assess([row], self.now)
        self.assertEqual(code, 1)
        self.assertIn("接力启动", message)
