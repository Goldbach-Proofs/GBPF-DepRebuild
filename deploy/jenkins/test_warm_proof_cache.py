import errno
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
from unittest.mock import Mock, patch

from warm_proof_cache import sweep


class WarmSweepTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.base = self.snapshot("first")

    def snapshot(self, name):
        path = self.root / name
        path.mkdir()
        (path / "verified-imports.json").write_text(json.dumps({"version": name}))
        return path

    def test_two_slots_refill_independently_and_duplicates_run_once(self):
        first_two = Barrier(2, timeout=5)
        third_started = Event()
        lock = Lock()
        seen, active = {}, set()

        def warm(base, verified, names, work, toolchain, ownership):
            name, = names
            with lock:
                self.assertNotIn(name, seen)
                self.assertTrue(work.is_dir())
                self.assertNotIn(work, seen.values())
                seen[name] = work
                active.add(name)
                self.assertLessEqual(len(active), 2)
            if name in ("Main", "Lib.A"):
                first_two.wait()
            if name == "Main":
                self.assertTrue(third_started.wait(5))
            if name == "Lib.B":
                third_started.set()
            with lock:
                active.remove(name)

        with patch("warm_proof_cache.warm", side_effect=warm), self.assertLogs(level="INFO") as log:
            result = sweep(self.base, self.cache, self.root, ["Main", "Lib.A", "Lib.A", "Lib.B"], 2)
        self.assertEqual(result, 0)
        self.assertEqual(set(seen), {"Main", "Lib.A", "Lib.B"})
        self.assertFalse(any(path.exists() for path in seen.values()))
        self.assertTrue(any("Finished 3/3 groups (0 incomplete)" in line for line in log.output))

    def test_new_generation_stops_dispatch_and_drains_active_groups(self):
        new = self.snapshot("release")
        active_base = self.base
        current = Mock(spec=Path)
        change_seen = Event()
        first_two = Barrier(2, timeout=5)
        finished = Event()

        def resolve(strict):
            if active_base == new:
                change_seen.set()
            return active_base

        def warm(base, verified, names, *args):
            nonlocal active_base
            self.assertEqual(base, self.base)
            first_two.wait()
            if names == ("Main",):
                active_base = new
            else:
                self.assertTrue(change_seen.wait(5))
                finished.set()

        current.resolve.side_effect = resolve
        with patch("warm_proof_cache.warm", side_effect=warm) as calls:
            self.assertIsNone(sweep(current, self.cache, self.root, ["Main", "Lib.A", "Lib.B"], 2))
        self.assertEqual(calls.call_count, 2)
        self.assertTrue(finished.is_set())

    def test_serial_sweep_refreshes_proof_only_snapshot_and_counts_failures(self):
        new = self.snapshot("proof-only")
        current = Mock(spec=Path)
        current.resolve.return_value = self.base
        seen = []

        def warm(base, verified, names, *args):
            seen.append((base, verified["version"]))
            if names == ("Lib.A",):
                current.resolve.return_value = new
                raise RuntimeError("cannot warm group")

        with patch("warm_proof_cache.snapshot_generation", return_value="same"), \
             patch("warm_proof_cache.warm", side_effect=warm), self.assertLogs(level="INFO") as log:
            self.assertEqual(sweep(current, self.cache, self.root, ["Lib.A", "Lib.B"], 1), 1)
        self.assertEqual(seen, [(self.base, "first"), (new, "proof-only")])
        self.assertIn("Warmed 1/2 groups; 1 incomplete", log.output[-1])

    def test_disk_full_stops_scheduling(self):
        with patch("warm_proof_cache.warm", side_effect=OSError(errno.ENOSPC, "disk full")) as calls, \
             self.assertLogs(level="WARNING"):
            self.assertEqual(sweep(self.base, self.cache, self.root, ["Lib.A", "Lib.B"], 1), 1)
        self.assertEqual(calls.call_count, 1)

    def test_targets_prioritizes_promoted_baseline_ahead_of_other_verified_modules(self):
        from warm_proof_cache import load_verified, targets

        (self.base / "research").mkdir()
        (self.base / "research/gaps.json").write_text('{"gaps":[]}')
        (self.base / "verified-imports.json").write_text(json.dumps({
            "Conjectures.Goldbach.Alpha": "a" * 64,
            "Conjectures.Goldbach.Zeta": "b" * 64,
        }))
        (self.base / "research/promoted-baseline.json").write_text(json.dumps({
            "version": 1,
            "modules": {
                "Conjectures.Goldbach.Zeta": {"sha256": "b" * 64},
                "Conjectures.Goldbach.PromotedOnly": {"sha256": "c" * 64},
            },
        }))
        verified = load_verified(self.base)
        ordered = list(targets(self.base, verified))
        self.assertEqual(ordered, [
            ("Conjectures.Goldbach.PromotedOnly",),
            ("Conjectures.Goldbach.Zeta",),
            ("Conjectures.Goldbach.Alpha",),
        ])
