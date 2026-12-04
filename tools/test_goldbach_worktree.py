"""Worktree hygiene for claim/release: the generated stub must not wedge the next claim."""

from __future__ import annotations

import contextlib
import io
import json
import unittest.mock as mock
import urllib.error
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import goldbach  # noqa: E402

GAP = {
    "id": "L-test-cut-deadbeefdeadbeefdeadbeef",
    "module": "Conjectures.Cuts.Taskdeadbeefdeadbeefdeadbeef",
    "file": "lean/Conjectures/Cuts/Taskdeadbeefdeadbeefdeadbeef.lean",
    "statement": "True",
    "imports": [],
}


class StubCleanupTest(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self._tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        os.chdir(self.repo)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_pristine_stub_is_removed(self):
        goldbach.write_template(GAP, "cut")
        self.assertTrue(pathlib.Path(GAP["file"]).is_file())
        self.assertTrue(goldbach.remove_released_stub(GAP, "cut"))
        self.assertFalse(pathlib.Path(GAP["file"]).exists())

    def test_edited_stub_is_kept(self):
        goldbach.write_template(GAP, "cut")
        path = pathlib.Path(GAP["file"])
        path.write_text(path.read_text(encoding="utf-8") + "\n-- my work\n", encoding="utf-8")
        self.assertFalse(goldbach.remove_released_stub(GAP, "cut"))
        self.assertTrue(path.is_file())

    def test_tracked_stub_is_kept(self):
        goldbach.write_template(GAP, "cut")
        subprocess.run(["git", "add", GAP["file"]], cwd=self.repo, check=True)
        self.assertFalse(goldbach.remove_released_stub(GAP, "cut"))
        self.assertTrue(pathlib.Path(GAP["file"]).is_file())

    def test_template_text_matches_written_file(self):
        for kind in ("prove", "cut", "refute"):
            with self.subTest(kind=kind):
                with tempfile.TemporaryDirectory() as tmp:
                    gap = dict(GAP)
                    gap["file"] = str(pathlib.Path(tmp) / "Task.lean")
                    goldbach.write_template(gap, kind)
                    self.assertEqual(
                        pathlib.Path(gap["file"]).read_text(encoding="utf-8"),
                        goldbach.template_text(gap, kind),
                    )


class LeaseLoadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.lease = pathlib.Path(self._tmp.name) / "goldbach-lease.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_corrupt_lease_reports_recovery(self):
        self.lease.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            goldbach.load_lease(self.lease)
        message = str(caught.exception)
        self.assertIn("cannot be used", message)
        self.assertIn("release --recover", message)

    def test_incomplete_lease_is_rejected(self):
        self.lease.write_text('{"token": "t"}', encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            goldbach.load_lease(self.lease)
        self.assertIn("missing the token/gap fields", str(caught.exception))

    def test_valid_lease_round_trips(self):
        state = {"token": "t", "gap": {"id": "L-x"}}
        self.lease.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(goldbach.load_lease(self.lease), state)


class ExportFallbackTest(unittest.TestCase):
    """A broken ResearchSupport.Defs target must not be reported as a broken proof."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        lean = self.root / "lean"
        lean.mkdir()
        (lean / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
        olean = lean / ".lake" / "packages" / "mathlib" / ".lake" / "build" / "lib" / "lean" / "Mathlib.olean"
        olean.parent.mkdir(parents=True)
        olean.write_bytes(b"")
        bindir = lean / ".lake" / "build" / "bin"
        bindir.mkdir(parents=True)
        (bindir / ("checklemma.exe" if os.name == "nt" else "checklemma")).write_bytes(b"")

    def tearDown(self):
        self._tmp.cleanup()

    def test_broken_helper_target_falls_back(self):
        gap = {"module": "Conjectures.Test.Demo", "statement": "True", "imports": []}
        out = self.root / "proof.kproof"
        calls = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            failed = list(args) == ["lake", "build", "ResearchSupport.Defs"]
            return subprocess.CompletedProcess(args, 3 if failed else 0, stdout="unknown target" if failed else "")

        def fake_check_output(args, **kwargs):
            calls.append(list(args))
            return "Lean (version 4.36.0, x86_64)"

        with mock.patch.object(goldbach.shutil, "which", return_value="/usr/bin/lake"), \
                mock.patch.object(goldbach.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(goldbach.subprocess, "check_output", side_effect=fake_check_output):
            ok, note = goldbach.try_export_local_kproof(self.root, gap, "prove", out)
        self.assertFalse(ok)
        self.assertIn("ResearchSupport.Defs", note or "")
        self.assertIn(["lake", "build", "ResearchSupport.Defs"], calls)


class StatusPollingTest(unittest.TestCase):
    """A transient desk outage must not drop a long `status --wait`."""

    def setUp(self):
        self.state = {"token": "t", "gap": "L-x", "kind": "prove", "problem": "goldbach"}

    def _run(self, failures, attempts=3, successes=None):
        calls = []
        queue = list(failures)

        def fake_desk(action, data, token=None, **kwargs):
            calls.append(action)
            if queue:
                raise queue.pop(0)
            return successes or {"gap": "L-x", "kind": "prove", "state": "accepted"}

        sleeps = []
        with mock.patch.object(goldbach, "desk", fake_desk), \
                mock.patch.object(goldbach.time, "sleep", lambda s: sleeps.append(s)), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                info = goldbach.poll_status(self.state, attempts=attempts)
            except BaseException as error:  # noqa: BLE001 - the failure is the assertion
                return calls, sleeps, error
        return calls, sleeps, info

    def test_transient_503_is_retried(self):
        calls, sleeps, info = self._run(
            [goldbach.DeskRefusal("status", 503, "task desk temporarily unavailable")]
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(info["state"], "accepted")

    def test_client_error_is_not_retried(self):
        calls, sleeps, error = self._run([goldbach.DeskRefusal("status", 404, "invalid_lease")])
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])
        self.assertIsInstance(error, SystemExit)

    def test_persistent_outage_gives_up(self):
        failures = [goldbach.DeskRefusal("status", 503, "unavailable") for _ in range(5)]
        calls, sleeps, error = self._run(failures, attempts=3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(sleeps), 2)
        self.assertIsInstance(error, SystemExit)
        self.assertIn("503", str(error))


class ReviewLookupTest(unittest.TestCase):
    """A typo in a lemma id must not surface as a urllib traceback."""

    def test_unknown_lemma_reports_instead_of_traceback(self):
        def boom(opener, url):
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

        with mock.patch.object(goldbach, "load_public_json", boom):
            with self.assertRaises(SystemExit) as caught:
                goldbach.read_reviews("L-does-not-exist-0000", 5)
        message = str(caught.exception)
        self.assertIn("Could not look up lemma", message)
        self.assertIn("commit SHA", message)


class ReleaseTerminalLeaseAndReasonsTest(unittest.TestCase):
    """Terminal server leases must still clear locally, and claim reasons must surface."""

    def test_release_clears_local_file_on_terminal_desk_refusal(self):
        for reason in ("lease_completed", "lease_released", "lease_expired", "invalid_lease"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                lease_path = pathlib.Path(tmp) / "goldbach-lease.json"
                lease_path.write_text('{"token":"tok","gap":{"id":"L-x"}}', encoding="utf-8")
                state = {"token": "tok", "gap": {"id": "L-x"}, "kind": "prove", "problem": "goldbach"}
                out = io.StringIO()
                with mock.patch.object(goldbach, "desk", side_effect=goldbach.DeskRefusal("release", 410, reason)), \
                        mock.patch.object(goldbach, "forget_user_lease") as forget, \
                        contextlib.redirect_stdout(out):
                    goldbach.release_checkout_lease(lease_path, state, "abandoned")
                self.assertFalse(lease_path.exists())
                forget.assert_called_once_with("tok")
                self.assertIn(reason, out.getvalue())

    def test_desk_refusal_formats_candidate_reasons_hint(self):
        payload = json.dumps({
            "error": "no_available_gap",
            "reasons": {"L-goldbach-cut-abc": "unknown_gap", "L-goldbach-cut-def": "cut_inactive"},
        }).encode("utf-8")
        http_err = urllib.error.HTTPError(
            "https://www.goldbach.tech/api/desk/claim", 409, "Conflict", None, io.BytesIO(payload),
        )
        opener = mock.MagicMock()
        opener.open.side_effect = http_err
        with mock.patch.object(goldbach.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(goldbach.DeskRefusal) as caught:
                goldbach.desk("claim", {"handle": "alice", "candidates": ["L-goldbach-cut-abc"]})
        self.assertEqual(caught.exception.reason, "no_available_gap")
        self.assertIn("L-goldbach-cut-abc: unknown_gap", str(caught.exception))
        self.assertIn("L-goldbach-cut-def: cut_inactive", str(caught.exception))

    def test_local_check_proof_allows_research_support_defs_without_listing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proof = (
                "import Mathlib\n"
                "import ResearchSupport.Defs\n"
                "import ResearchSupport.Defs.JoshiAbc\n\n"
                "theorem Conjectures.JoshiAbc.Demo : True := trivial\n"
            ).encode("utf-8")
            goldbach.local_check_proof(proof, {"module": "Conjectures.JoshiAbc.Demo", "imports": []}, root)
            bad = b"import ResearchSupport.GRH\ntheorem Conjectures.JoshiAbc.Demo : True := trivial\n"
            with self.assertRaises(SystemExit):
                goldbach.local_check_proof(bad, {"module": "Conjectures.JoshiAbc.Demo", "imports": []}, root)


if __name__ == "__main__":
    unittest.main()
