"""Offline checks of the real check entry point and the workflow's dispatch step."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor


class EntryTests(unittest.TestCase):
    def invoke(self, outcomes, *, actions=True, minutes=5):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "output"
            out.touch()
            with (patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}, clear=True),
                  patch.object(sys, "argv", ["monitor.py", "check", "admin"]),
                  patch.multiple(monitor, IN_ACTIONS=actions, LOOP_MINUTES=minutes, CHECK_INTERVAL_MIN=5),
                  patch.object(monitor, "_latest_enc", return_value=b"stub"),
                  patch.object(monitor, "load_customers", return_value=[]),
                  patch.object(monitor, "check", side_effect=outcomes) as check,
                  patch.object(monitor, "service_alert", return_value=(True, [])),
                  patch.object(monitor, "log"),
                  patch.object(monitor.time, "sleep"),
                  patch.object(monitor.time, "monotonic", return_value=0),
                  patch.object(monitor.random, "uniform", return_value=0),
                  self.assertRaises(SystemExit) as result):
                monitor.main()
            self.assertEqual(check.call_count, len(outcomes))
            return result.exception.code, out.read_text().splitlines()

    def test_stop_after_active_round(self):
        for outcomes in ([None], [True, None], [False, None], [True, False, None]):
            with self.subTest(outcomes=outcomes):
                self.assertNotIn("relay=yes", self.invoke(outcomes)[1])

    def test_only_one_final_decision(self):
        self.assertEqual(self.invoke([True] * 24, minutes=115), (0, ["relay=yes"]))
        self.assertEqual(self.invoke([True, False, True]), (0, ["relay=yes"]))
        self.assertEqual(self.invoke([False, False]), (1, ["relay=yes"]))

    def test_no_fatal_or_local_relay(self):
        self.assertEqual(self.invoke([True, monitor.StateError()]), (1, []))
        self.assertEqual(self.invoke([True, True], actions=False), (0, []))
        self.assertEqual(self.invoke([True], minutes=0), (0, []))

    def test_unverified_roster_cannot_start_chain(self):
        with (patch.object(monitor, "load_state", return_value={}),
              patch.object(monitor, "save_state")):
            status, output = self.invoke([monitor.RosterUnavailable()] * 2)
        self.assertEqual(status, 1)
        self.assertNotIn("relay=yes", output)


class WorkflowTests(unittest.TestCase):
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/monitor.yml").read_text()

    def script(self, step):
        block = self.workflow.split("- name: " + step + "\n", 1)[1]
        lines = []
        for line in block.split("run: |\n", 1)[1].splitlines():
            if line.strip() and not line.startswith(" " * 10):
                break
            lines.append(line)
        return textwrap.dedent("\n".join(lines))

    def test_cache_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state" / "state.json"
            path.parent.mkdir()
            for restored, present, valid in [("state-42-1", False, False), ("", True, False),
                                             ("state-42-2", True, False), ("state-42-1", True, True)]:
                if present:
                    path.write_text("stub")
                result = subprocess.run(["bash", "-ec", self.script("Check predecessor")],
                                        env={"EXPECTED": "state-42-1", "RESTORED": restored},
                                        cwd=directory, capture_output=True)
                self.assertEqual(result.returncode == 0, valid)

    def test_wiring(self):
        self.assertIn("cancel-in-progress: false", self.workflow)
        self.assertIn("needs.check.outputs.saved == 'true'", self.workflow)
        self.assertIn("saved: ${{ steps.confirm.outcome == 'success' }}", self.workflow)
        self.assertIn("saved_attempt: ${{ github.run_attempt }}", self.workflow)
        self.assertIn("SAVED_ATTEMPT: ${{ needs.check.outputs.saved_attempt }}", self.workflow)
        self.assertNotIn("saved_key", self.workflow.lower())
        self.assertNotIn("cache-matched-key", self.workflow.split("    outputs:", 1)[1].split("    steps:", 1)[0])
        self.assertIn("lookup-only: true", self.workflow)
        self.assertIn("fail-on-cache-miss: true", self.workflow)
        self.assertEqual(self.workflow.count("actions: write"), 1)
        self.assertNotIn("actions: write", self.workflow.split("\n  relay:")[0])
        self.assertNotIn("secrets.", self.workflow.split("\n  relay:")[1])

    def test_exact_key_required_before_handoff(self):
        for hit, matched, valid in [("true", "state-42-2", True), ("false", "state-42-2", False),
                                    ("true", "state-42-1", False), ("true", "state-41-2", False),
                                    ("true", "state-42-20", False), ("true", "", False),
                                    ("true", "state-**-2", False), ("", "state-42-2", False)]:
            with self.subTest(hit=hit, matched=matched):
                result = subprocess.run([shutil.which("bash"), "-ec", self.script("Confirm saved key")],
                                        env={"PATH": "", "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "2",
                                             "HIT": hit, "MATCHED": matched},
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, valid)
                self.assertNotIn("state-", result.stdout + result.stderr)

    def dispatch(self, *, outcome="success", retried="false", runs=(), attempt="2", fail=False):
        # Only jq is available on PATH. Even a broken mock cannot reach the real CLI.
        with tempfile.TemporaryDirectory() as directory:
            jq = shutil.which("jq")
            if not jq:
                self.skipTest("jq required for the Actions shell step")
            (Path(directory) / "jq").symlink_to(jq)
            stub = """
            gh() {
              if [[ "$2" == --method ]]; then
                echo "$*"
              else
                [[ "$FAIL" == False ]] || return 1
                echo "$RESPONSE"
              fi
            }
            sleep() { echo "wait $1"; }
            """
            env = {"PATH": directory, "GITHUB_REPOSITORY": "stub/repo", "GITHUB_RUN_ID": "42",
                   "OUTCOME": outcome, "RETRIED": retried, "FAIL": str(fail),
                   "GITHUB_RUN_ATTEMPT": "2", "SAVED_ATTEMPT": attempt,
                   "RESPONSE": json.dumps({"workflow_runs": runs})}
            result = subprocess.run([shutil.which("bash"), "-c", stub + self.script("Relay next run")],
                                    env=env, cwd=directory, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode == 0, not fail and attempt in ("1", "2"), result.stderr)
            return result.stdout

    def test_relay_rerun_uses_verified_attempt_without_key_output(self):
        out = self.dispatch(attempt="1")
        self.assertEqual(out.count("POST"), 1)
        self.assertIn("inputs[previous_state]=state-42-1", out)
        self.assertNotIn("state-42-2", out)

    def test_queue_and_single_dispatch(self):
        for event in ("schedule", "workflow_dispatch"):
            queued = {"id": 43, "status": "pending", "event": event, "display_title": "monitor / check"}
            self.assertNotIn("POST", self.dispatch(runs=[queued]))
            self.assertNotIn("wait", self.dispatch(outcome="failure", runs=[queued]))
        out = self.dispatch(runs=[dict(queued, display_title="monitor / manual"),
                                  dict(queued, id=42), dict(queued, status="completed")])
        self.assertEqual(out.count("POST"), 1)
        self.assertIn("inputs[previous_state]=state-42-2", out)
        self.assertIn("inputs[relay_retry]=false", out)

    def test_one_backoff_only(self):
        out = self.dispatch(outcome="failure")
        self.assertIn("wait 600", out)
        self.assertIn("inputs[relay_retry]=true", out)
        self.assertNotIn("POST", self.dispatch(outcome="failure", retried="true"))
        self.assertIn("inputs[relay_retry]=false", self.dispatch(retried="true"))

    def test_fail_closed(self):
        self.assertNotIn("POST", self.dispatch(outcome="cancelled"))
        self.assertNotIn("POST", self.dispatch(fail=True))
        for invalid in ("", "0", "01", "3", "***", "1+1"):
            self.assertNotIn("POST", self.dispatch(attempt=invalid))
