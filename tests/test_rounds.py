import ast
import datetime as dt
import json
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from rounds import (RosterUnavailable, confirm_roster, current_roster, deliver_pending,
                    destinations, plan, prune_pending, summary, track_round)
from watchdog import assess, enrich, kind


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.targets = destinations({"email": ["one@example.invalid"]})
        self.record = {"seen": {}, "alerts": 0}
        self.stats = {}
        self.events = []
        self.saved = []

    def attempt(self, failures=(), available=None, failed=(), limit=0):
        if available is None:
            available = {"a:1": 100}
        plan(self.record, available, failed, lambda key: key.split(":")[0], self.targets, limit)

        def send(leg, keys, channel):
            self.events.append((leg, keys, channel))
            return leg not in failures and next(iter(channel)) not in failures

        def persist():
            self.saved.append(json.dumps(self.record))

        return deliver_pending(self.record, available, self.targets, send, persist, self.stats, "now")

    def test_both_success_no_repeat(self):
        self.assertFalse(self.attempt())
        self.attempt()
        self.assertEqual([e[0] for e in self.events], ["short", "detail"])
        self.assertEqual(self.record["alerts"], 1)
        self.assertEqual(self.record["pending"], [])

    def test_restart_only_missing_leg_even_at_limit(self):
        for missing in ("short", "detail"):
            with self.subTest(missing=missing):
                self.setUp()
                self.assertTrue(self.attempt([missing], limit=1))
                self.record = json.loads(self.saved[-1])
                self.attempt(limit=1)
                self.assertEqual([e[0] for e in self.events], ["short", "detail", missing])
                self.assertEqual(self.record["alerts"], 1)
                self.assertEqual(self.stats["mail_errors"], 1)
                self.assertEqual(self.stats["retries"], 1)
                self.assertNotIn("example.invalid", self.saved[-1])

    def test_both_fail_then_recover(self):
        self.assertTrue(self.attempt(["short", "detail"]))
        self.assertFalse(self.attempt(["short", "detail"]))
        self.attempt()
        self.assertEqual(len(self.events), 6)
        self.assertEqual(self.record["alerts"], 1)
        self.assertEqual(self.stats["delivery_errors"], 4)

    def test_recovery_after_checkpoint_between_messages(self):
        self.attempt()
        self.record = json.loads(self.saved[0])
        self.events.clear()
        self.attempt()
        self.assertEqual([x[0] for x in self.events], ["detail"])

    def test_gone_offers_not_retried(self):
        self.attempt(["short"])
        self.attempt(available={})
        self.assertEqual(len(self.events), 2)
        self.assertFalse(self.record["pending"])
        self.attempt()
        self.assertEqual(len(self.events), 4)

    def test_unknown_keeps_pending_and_new_source_independent(self):
        self.attempt(["detail"])
        self.attempt(available={"b:2": 20}, failed={"a"})
        self.assertEqual(self.events[-1][1], ["b:2"])
        self.attempt(available={"a:1": 100, "b:2": 20})
        self.assertEqual(len(self.events), 5)
        self.assertEqual(self.events[-1][:2], ("detail", ["a:1"]))

    def test_price_drop_replaces_stale_batch(self):
        self.attempt(["detail"])
        self.attempt(available={"a:1": 50})
        self.assertEqual([x[0] for x in self.events], ["short", "detail"] * 2)
        self.assertEqual(self.record["alerts"], 1)

    def test_only_failed_endpoint_retried(self):
        self.targets = destinations({"email": ["one@example.invalid"], "pushplus": "fixture"})
        self.attempt(["email"])
        self.attempt()
        self.assertEqual(len(self.events), 6)
        self.assertTrue(all("email" in event[2] for event in self.events[4:]))
        self.assertEqual(self.record["alerts"], 1)

    def test_replaced_recipient_not_sent_old_retry(self):
        self.attempt(["short"])
        self.targets = destinations({"email": ["two@example.invalid"]})
        self.attempt()
        self.assertEqual(len(self.events), 2)
        self.assertFalse(self.record["pending"])

    def test_confirmed_sold_out_only_drops_that_offer(self):
        self.attempt(["detail"], {"a:1": 100, "a:2": 90})
        self.attempt(available={"a:2": 90})
        self.assertEqual(self.events[-1][:2], ("detail", ["a:2"]))

    def test_old_state_and_cap(self):
        self.record = {"seen": {"a:1": 100}, "alerts": 1}
        self.attempt(available={"a:1": 100, "b:1": 25}, limit=1)
        self.assertFalse(self.events)
        self.assertFalse(self.record["pending"])

    def test_paused_and_removed(self):
        self.attempt(["detail"])
        records = {"paused": self.record, "gone": {}}
        prune_pending(records, {"paused"}, set())
        self.assertNotIn("gone", records)
        self.assertNotIn("pending", records["paused"])


class RosterAndReportTests(unittest.TestCase):
    def test_snapshot_unavailable_or_changed(self):
        for fetch in (lambda: "", lambda: "different", Mock(side_effect=OSError)):
            with self.assertRaises(RosterUnavailable):
                confirm_roster("fixture", fetch)
        confirm_roster("fixture", lambda: "fixture\n")
        self.assertEqual(current_roster(lambda: "valid"), "valid")

    def test_no_stale_branch_or_sends_before_recheck(self):
        src = (Path(__file__).resolve().parents[1] / "monitor.py").read_text(encoding="utf-8")
        funcs = {f.name: ast.unparse(f) for f in ast.parse(src).body if isinstance(f, ast.FunctionDef)}
        self.assertIn("if IN_ACTIONS:\n        return current_roster(_fetch_main_roster)", funcs["_latest_enc"])
        check = funcs["check"]
        self.assertLess(check.index("fetch_all("), check.rindex("confirm_roster("))
        self.assertLess(check.rindex("confirm_roster("), check.index("customer_notices("))
        self.assertLess(check.rindex("confirm_roster("), check.index("deliver_pending("))
        self.assertIn("except RosterUnavailable:", funcs["run_once"])

    def test_summary_empty_interval(self):
        now = dt.datetime.now(dt.timezone.utc)
        stats = track_round({}, now, 5, "complete")
        lines, problems = summary(stats, 0, 15)
        self.assertIn("样本不足", lines[0])
        self.assertFalse(problems)

    def test_coverage_and_failures(self):
        state = {}
        start = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
        for minute, result in [(0, "complete"), (5, "complete"), (10, "partial"), (15, "failed"),
                               (20, "config"), (40, "complete")]:
            stats = track_round(state, start + dt.timedelta(minutes=minute), 5, result)
        lines, problems = summary(stats, 1, 15)
        self.assertEqual(stats["rounds"], 6)
        self.assertIn("25.0%", lines[0])
        self.assertIn("20.0 分钟", lines[-1])
        self.assertEqual(len(problems), 4)


class ReportRoutingTests(unittest.TestCase):
    def test_render_and_rollover_without_network(self):
        # Load just the report formatter; no module entry point, driver, credentials or real transports.
        file = Path(__file__).resolve().parents[1] / "monitor.py"
        func = next(f for f in ast.parse(file.read_text(encoding="utf-8")).body
                    if isinstance(f, ast.FunctionDef) and f.name == "daily_report")
        submit = Mock(side_effect=[(False, []), (True, [])])
        env: dict[str, Any] = {"dt": dt, "BEIJING": dt.timezone.utc, "REPORT_HOUR": 0,
               "CHECK_INTERVAL_MIN": 5, "OPERATORS": {"sample": "Sample"},
               "destinations": destinations, "summary": summary, "canary": lambda op: 0,
               "complete": lambda ops, failed: False, "service_alert": submit,
               "report_subject": lambda failed, warning: "warning" if warning else "normal"}
        exec(compile(ast.Module(body=[func], type_ignores=[]), "report-only", "exec"), env)
        state: dict[str, Any] = {"customers": {}}
        now = dt.datetime.now(dt.timezone.utc)
        track_round(state, now, 5, "partial")
        active = [{"id": "sample", "operators": ["sample"], "notify": {"email": ["one@example.invalid"]}}]
        self.assertFalse(env["daily_report"](state, active, active, {"sample"}))
        self.assertEqual(state["period"]["partial"], 1)
        self.assertNotIn("last_report", state)
        self.assertTrue(env["daily_report"](state, active, active, {"sample"}))
        title, body = submit.call_args.args
        self.assertEqual(title, "warning")
        self.assertIn("部分失败 1 轮", body)
        self.assertNotIn("example.invalid", body)
        self.assertNotIn("partial", state["period"])
        self.assertFalse(env["daily_report"](state, active, active, set()))
        self.assertEqual(submit.call_count, 2)


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc)
        self.run_data: dict[str, Any] = {"id": 42, "event": "workflow_dispatch", "head_branch": "main",
                         "actor": {"login": "github-actions[bot]"}, "status": "in_progress",
                         "run_started_at": self.now.isoformat()}

    def test_check_job_evidence(self):
        run = self.run_data
        self.assertEqual(assess([run], self.now)[0], 2)
        jobs = [{"steps": [{"name": "Restore state", "conclusion": "success"},
                           {"name": "Run monitor", "status": "in_progress"}]}]
        enrich([run], lambda url: {"jobs": jobs})
        code, message = assess([run], self.now)
        self.assertEqual(code, 0)
        self.assertIn("自动接力", message)
        run["triggering_actor"] = {"type": "User", "login": "fixture"}
        self.assertEqual(kind(run), "手动查询")
        jobs[0]["steps"][1]["conclusion"] = "failure"
        self.assertEqual(assess([run], self.now)[0], 1)

    def test_test_and_queue_not_healthy(self):
        run = self.run_data
        run["inputs"] = {"mode": "test-notify"}
        self.assertEqual(kind(run), "测试通知")
        self.assertEqual(assess([run], self.now)[0], 2)
        run["status"] = "queued"
        run["inputs"] = {"mode": "check"}
        code, message = assess([run], self.now)
        self.assertEqual(code, 2)
        self.assertIn("排队", message)

    def test_restore_skipped_excludes_dispatch(self):
        run = self.run_data
        run["jobs"] = [{"steps": [{"name": "Restore state", "conclusion": "skipped"}]}]
        self.assertEqual(kind(run), "非查询任务")
        self.assertEqual(assess([run], self.now)[0], 2)

    def test_cancellation_unknown(self):
        run = dict(self.run_data, inputs={"mode": "check"}, status="completed",
                   updated_at=self.now.isoformat(), conclusion="cancelled")
        self.assertEqual(assess([run], self.now)[0], 2)
