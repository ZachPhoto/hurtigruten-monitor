import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from safety import (StateReader, atomic_write, checked_payload, checked_state,
                    complete, editable, existing_roster, next_id, report_subject, validate_ids)


class SafetyTests(unittest.TestCase):
    def test_complete(self):
        self.assertTrue(complete(["A", "B"], set()))

    def test_partial_or_total_failure(self):
        for failures in ({"A"}, {"B"}, {"A", "B"}):
            self.assertFalse(complete(["A", "B"], failures))
            self.assertNotIn("正常", report_subject(failures))

    def test_other_source_does_not_block(self):
        self.assertTrue(complete(["B"], {"A"}))
        self.assertFalse(complete([], set()))

    def test_daily_warning(self):
        self.assertNotIn("正常", report_subject(set(), True))
        self.assertIn("正常", report_subject(set()))

    def test_duplicate_id(self):
        for bad in ([{"id": "A"}, {"id": "A"}], [{}], [{"id": " "}]):
            with self.assertRaises(ValueError):
                validate_ids(bad)

    def test_id_after_removal(self):
        self.assertEqual(next_id([{"id": "C001"}, {"id": "C003"}]), "C004")

    def test_missing_plaintext(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sample.json"
            self.assertEqual(editable(p), {"customers": []})
            p.with_suffix(".enc").write_bytes(b"fixture")
            with self.assertRaises(ValueError):
                editable(p)

    def test_payload(self):
        with self.assertRaises(ValueError):
            checked_payload({"customers": []})
        sample = {"customers": [{"id": "test"}]}
        self.assertEqual(json.loads(checked_payload(sample)), sample)

    def test_missing_state(self):
        with self.assertRaises(ValueError):
            checked_state(None)
        self.assertEqual(checked_state(None, True), {"customers": {}})

    def test_corrupt_state_never_reset(self):
        for raw in (b"", b"{", b"{}", b'{"customers":{"test":{}}}'):
            with self.assertRaises(ValueError):
                checked_state(raw, True)

    def test_preserve_existing_state(self):
        sample = {"customers": {"test": {"seen": {"x": 1}}}}
        self.assertEqual(checked_state(json.dumps(sample), True), sample)

    def test_interrupted_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "example"
            atomic_write(p, b"old")
            with patch("safety.os.replace", side_effect=OSError), self.assertRaises(OSError):
                atomic_write(p, b"new")
            self.assertEqual(p.read_bytes(), b"old")
            self.assertEqual(list(Path(d).iterdir()), [p])


class MigrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.p = Path(folder.name) / "fixture"

    def test_startup_missing_then_loss(self):
        read = StateReader().read
        warnings = []
        self.assertEqual(read(self.p, warnings.append), {"customers": {}})
        self.assertEqual(len(warnings), 1)
        atomic_write(self.p, b'{"customers":{},"runs_since_report":2}')
        self.assertEqual(read(self.p, warnings.append)["runs_since_report"], 2)
        self.p.unlink()
        with self.assertRaises(ValueError):
            read(self.p, warnings.append)

    def test_damaged_startup_state_untouched(self):
        self.p.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            StateReader().read(self.p, self.fail)
        self.assertEqual(self.p.read_bytes(), b"bad")

    def test_order_missing_or_blank(self):
        with self.assertRaises(FileNotFoundError):
            existing_roster(self.p, self.fail)
        self.assertFalse(self.p.exists())
        self.p.write_bytes(b"  ")
        with self.assertRaises(ValueError):
            existing_roster(self.p, self.fail)
        self.assertEqual(self.p.read_bytes(), b"  ")

    def test_unreadable_or_duplicate_roster(self):
        self.p.write_text("fixture", encoding="utf-8")
        for text in ("{", "{}", "null", '[{"id":"T"},{"id":"T"}]', '[{"id":"a b"}]'):
            with self.assertRaises(ValueError):
                existing_roster(self.p, lambda blob: text)
        self.assertEqual(self.p.read_bytes(), b"fixture")

    def test_legacy_and_explicit_empty_roster(self):
        self.p.write_text("fixture", encoding="utf-8")
        self.assertEqual(existing_roster(self.p, lambda blob: '[]'), {"customers": []})
        loaded = existing_roster(self.p, lambda blob: '[{"id":"T"}]')
        self.assertEqual(loaded, {"customers": [{"id": "T"}]})

    def test_state_read_denied_is_not_first_run(self):
        with patch.object(Path, "read_bytes", side_effect=PermissionError), self.assertRaises(PermissionError):
            StateReader().read(self.p, self.fail)
