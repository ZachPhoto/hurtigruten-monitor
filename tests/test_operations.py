import ast
import base64
import datetime as dt
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from checkpoints import Checkpoints, MAGIC
from nacl.public import PrivateKey, SealedBox

from safety import alert_channels, operational_message, owner_channels, record_round
from watchdog import assess


class OwnerTests(unittest.TestCase):
    def test_fixed_address(self):
        owner = "owner@example.invalid"
        with patch.dict(os.environ, {"ADMIN_NOTIFY": '{"email": ["other@example.invalid"]}'}):
            self.assertEqual(owner_channels(owner), {"email": [owner]})

    def test_no_fallback(self):
        for value in (None, "", [], "invalid", "a@b.test,b@c.test", "a@b.test;b@c.test",
                      "a@b.test\nBcc: other@c.test", "name <x@example.org>", "a@b.test\n"):
            self.assertEqual(owner_channels(value), {})

    def test_sealed_owner_only(self):
        key = PrivateKey.generate()
        address = "one@example.invalid"
        payload = b"owner-alert-only/v1\x00" + address.encode("ascii")
        blob = base64.b64encode(SealedBox(key.public_key).encrypt(payload)).decode("ascii")
        with patch("safety._OWNER_DESTINATION", blob), patch.dict(os.environ, {
            "SMTP_USER": "sender@example.invalid", "ADMIN_NOTIFY": '{"email":["other@example.invalid"]}'
        }):
            self.assertEqual(alert_channels(lambda: key), {"email": [address]})
            self.assertEqual(alert_channels(PrivateKey.generate), {})

    def test_reject_other_payloads(self):
        key = PrivateKey.generate()
        for payload in (b"{}", b"one@example.invalid", b"owner-alert-only/v1\x00a@b.test,c@d.test",
                        b"owner-alert-only/v1\x00a@b.test\nBcc: c@d.test"):
            blob = base64.b64encode(SealedBox(key.public_key).encrypt(payload)).decode("ascii")
            with patch("safety._OWNER_DESTINATION", blob):
                self.assertEqual(alert_channels(lambda: key), {})

    def test_invalid_ciphertext_or_missing_key(self):
        with patch("safety._OWNER_DESTINATION", "not base64!"):
            self.assertEqual(alert_channels(PrivateKey.generate), {})
        self.assertEqual(alert_channels(lambda: None), {})

    def test_wiring(self):
        # Check the production route without importing any notifier or making network calls.
        path = Path(__file__).resolve().parents[1] / "monitor.py"
        funcs = {n.name: n for n in ast.parse(path.read_text(encoding="utf-8")).body
                 if isinstance(n, ast.FunctionDef)}
        guard = funcs["service_alert"]
        self.assertEqual([arg.arg for arg in guard.args.args], ["title", "body"])
        self.assertIn("pinned_alert_channels(_private_key)", ast.unparse(guard))
        self.assertNotIn("SMTP_USER", ast.unparse(guard))
        self.assertNotIn("admin_channels", ast.unparse(guard))
        route = ast.unparse(funcs["notify"])
        self.assertIn("notice = operational_message(who, title)", route)
        self.assertIn("return service_alert(*notice)", route)
        self.assertLess(route.index("return service_alert"), route.index("return _deliver"))
        for name in ("check", "run_loop", "daily_report", "crash_alert"):
            self.assertNotIn("_deliver(", ast.unparse(funcs[name]))
        for name in ("check", "run_loop", "daily_report"):
            self.assertIn("service_alert(", ast.unparse(funcs[name]))
        # All legacy automatic admin producers must match the pinned route. A title
        # change must not silently turn one into a general-channel notification.
        alarms = []
        for name in ("check", "crash_alert"):
            for node in ast.walk(funcs[name]):
                if not isinstance(node, ast.Call) or ast.unparse(node.func) != "notify":
                    continue
                if isinstance(node.args[0], ast.Constant) and node.args[0].value == "admin":
                    subject = node.args[2]
                    assert isinstance(subject, ast.JoinedStr)
                    first = subject.values[0]
                    assert isinstance(first, ast.Constant) and isinstance(first.value, str)
                    prefix = first.value
                    self.assertIsNotNone(operational_message("admin", prefix))
                    alarms.append(prefix)
        self.assertEqual(len(alarms), 4)

    def test_legacy_alarm_privacy(self):
        title, body = operational_message("admin", "【发送失败】客户 fixture 未收到提醒")
        self.assertNotIn("fixture", title + body)
        for prefix in ("【监控异常】", "【监控恢复】"):
            self.assertEqual(operational_message("admin", prefix)[0], prefix)

    def test_customer_and_private_routes_unchanged(self):
        for who, title in (("fixture", "有票了！"), ("fixture", "【监控异常】"),
                           ("admin", "【客户名单备份】"), ("admin", "【客户资料已更新】"),
                           ("admin", "【预览】"), ("alerts", "【测试】")):
            self.assertIsNone(operational_message(who, title))

    def test_plain_text_alarm_is_not_an_admin_alarm(self):
        path = Path(__file__).resolve().parents[1] / "monitor.py"
        funcs = {n.name: n for n in ast.parse(path.read_text(encoding="utf-8")).body
                 if isinstance(n, ast.FunctionDef)}
        check = ast.unparse(funcs["check"])
        if "alarm_text" in funcs:  # The upstream plain-text update adds the short alert.
            self.assertIn("notify(cid, c.get('notify', {}), *alarm_text(c, new))", check)
            self.assertLess(check.index("alarm_text(c, new)"), check.index("alert_text(c, new)"))
        self.assertIn("delivered, errors = notify(cid, c.get('notify', {}), title, body)", check)
        self.assertLess(check.index("if delivered:"), check.index("st['alerts'] += 1"))

    def test_gap_and_recovery(self):
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        state = {}
        self.assertFalse(record_round(state, now, 5))
        self.assertTrue(record_round(state, now + dt.timedelta(minutes=15), 5))
        self.assertFalse(record_round(state, now + dt.timedelta(minutes=20), 5))
        self.assertFalse(record_round(state, now + dt.timedelta(minutes=40), 20))


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "sample"
        self.db = Path(folder.name) / "durable.db"
        self.key = os.urandom(32)
        self.state: dict = {"customers": {"fixture-only": {"seen": {"abc": 1}}}}
        self.path.write_text(json.dumps(self.state), encoding="utf-8")

    def test_migrate_and_restart(self):
        self.assertEqual(Checkpoints(self.key).read(self.path, self.fail), self.state)
        raw = self.path.read_bytes()
        self.assertTrue(raw.startswith(MAGIC))
        self.assertNotIn(b"fixture-only", raw)
        self.assertEqual(Checkpoints(self.key).read(self.path, self.fail), self.state)

    def test_wrong_key_and_tampering(self):
        Checkpoints(self.key).read(self.path, self.fail)
        raw = self.path.read_bytes()
        with self.assertRaises(ValueError):
            Checkpoints(os.urandom(32)).read(self.path, self.fail)
        self.assertEqual(self.path.read_bytes(), raw)
        self.path.write_bytes(raw[:-1])
        with self.assertRaises(ValueError):
            Checkpoints(self.key).read(self.path, self.fail)

    def test_cache_loss_requires_restart(self):
        store = Checkpoints(self.key)
        store.read(self.path, self.fail)
        self.path.unlink()
        with self.assertRaises(ValueError):
            store.read(self.path, self.fail)
        with self.assertRaises(ValueError):
            store.save(self.path, self.state)

    def test_migrate_and_restore_database(self):
        Checkpoints(self.key).read(self.path, self.fail)
        store = Checkpoints(self.key, self.db)
        self.assertEqual(store.read(self.path, self.fail), self.state)
        self.state["n"] = 3
        store.save(self.path, self.state)
        self.path.unlink()
        self.assertNotIn(b"fixture-only", self.db.read_bytes())
        self.assertEqual(Checkpoints(self.key, self.db).read(self.path, self.fail), self.state)

    def test_stale_writer(self):
        first, second = Checkpoints(self.key, self.db), Checkpoints(self.key, self.db)
        first.read(self.path, self.fail)
        second.read(self.path, self.fail)
        first.save(self.path, {"customers": {}, "n": 2})
        with self.assertRaises(ValueError):
            second.save(self.path, self.state)
        self.assertEqual(Checkpoints(self.key, self.db).read(self.path, self.fail)["n"], 2)

    def test_broken_database_never_overwritten(self):
        self.db.write_bytes(b"bad")
        with self.assertRaises(sqlite3.DatabaseError):
            Checkpoints(self.key, self.db).read(self.path, self.fail)
        self.assertEqual(self.db.read_bytes(), b"bad")

    def test_no_blank_database(self):
        self.path.unlink()
        with self.assertRaises(ValueError):
            Checkpoints(self.key, self.db).read(self.path, self.fail)
        self.assertFalse(self.db.exists())


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc)
        self.run_info = {"event": "schedule", "head_branch": "main", "status": "completed",
                         "updated_at": self.now.isoformat(), "conclusion": "success"}

    def test_manual_or_queued_not_proof(self):
        self.assertEqual(assess([{**self.run_info, "event": "workflow_dispatch"},
                                 {**self.run_info, "status": "queued"}], self.now)[0], 2)

    def test_active_manual_cannot_prove_schedule(self):
        manual = {**self.run_info, "event": "workflow_dispatch", "status": "in_progress"}
        self.assertEqual(assess([manual, self.run_info], self.now + dt.timedelta(hours=2))[0], 2)

    def test_gap(self):
        self.assertEqual(assess([self.run_info], self.now)[0], 0)
        later = self.now + dt.timedelta(minutes=16)
        self.assertEqual(assess([self.run_info], later)[0], 1)
        running = {**self.run_info, "status": "in_progress", "run_started_at": self.now.isoformat()}
        self.assertEqual(assess([running, self.run_info], later)[0], 0)
        self.assertEqual(assess([running], self.now + dt.timedelta(hours=3))[0], 1)
