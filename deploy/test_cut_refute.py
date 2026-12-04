"""Opt-in kernel replay uses the repository's pinned Lean and a fresh TLS/SQLite desk."""
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from unittest import skipUnless

from deploy.test_desk_scale import DeskServerTestCase, PROBLEMS, ROOT

sys.path.insert(0, str(ROOT / "deploy/jenkins"))
from tools import goldbach as cli
from assemble import prepare_assembly
from github_revision import REPO
from prepare_proof import prepare
from verdict_manifest import module_path
from verify_proof import ProofRejected, mode_for, verifier_manifest

DESK = "/api/desk/"
PARENT = "L-goldbach-cut-integration"
NEGATIVE = PARENT + "-negative"
OTHER = PARENT + "-other"
P = "∀ k : ℕ, 0 + k = k"
A = "∀ n : ℕ, n = 0"
B = "∀ n : ℕ, n + 0 = n"
C = "∀ n : ℕ, n = n"

# Cuts are frozen in production; this suite exercises the enabled behaviour end to end.
os.environ["GOLDBACH_CUTS_ENABLED"] = "1"


class CutFlow(DeskServerTestCase):
    def configure_catalogue(self, folder):
        data = json.loads((folder / "gaps.json").read_bytes())
        root = {**data["gaps"][0], "id": PARENT, "statement": P, "parallel": True,
                "module": "Conjectures.Fixtures.Parent", "file": "lean/Conjectures/Fixtures/Parent.lean",
                "reductions": True}
        data["gaps"].append(root)
        for key, statement, name in ((NEGATIVE, f"¬ ({P})", "Negative"), (OTHER, "True", "Other")):
            data["gaps"].append({**root, "id": key, "statement": statement,
                                 "module": "Conjectures.Fixtures." + name,
                                 "file": f"lean/Conjectures/Fixtures/{name}.lean"})
        inp1, inp2, bridge, sr_parent = (
            PARENT + "-sr-inp1", PARENT + "-sr-inp2", PARENT + "-sr-bridge", PARENT + "-sr-parent",
        )
        sr_a = "∀ m : ℕ, m + 1 = 1 + m"
        sr_b = "∀ m : ℕ, 1 * m = m"
        for key, statement, name in (
            (inp1, sr_a, "SrInp1"),
            (inp2, sr_b, "SrInp2"),
            (bridge, f"({sr_a}) → ({sr_b}) → (True)", "SrBridge"),
        ):
            data["gaps"].append({
                **root, "id": key, "statement": statement, "challenge_only": True,
                "module": "Conjectures.Fixtures." + name,
                "file": f"lean/Conjectures/Fixtures/{name}.lean",
            })
        data["gaps"].append({
            **root, "id": sr_parent, "statement": "True", "challenge_only": True,
            "module": "Conjectures.Fixtures.SrParent",
            "file": "lean/Conjectures/Fixtures/SrParent.lean",
            "depends_on": [inp1, inp2, bridge],
            "static_reductions": [{"inputs": [inp1, inp2], "bridge": bridge, "request_id": "test-sr"}],
        })
        (folder / "gaps.json").write_text(json.dumps(data))
        problems_data = json.loads((folder / "problems.json").read_bytes())
        ext_slug = next(s for s in problems_data if s != "erdos" and problems_data[s]["gaps"])
        ext_gap = problems_data[ext_slug]["gaps"][0]
        ext_gap["depends_on"] = [*ext_gap.get("depends_on", ()), sr_parent]
        (folder / "problems.json").write_text(json.dumps(problems_data))
        promoted_src = ROOT / "research/promoted-baseline.json"
        if promoted_src.is_file():
            (folder / "promoted-baseline.json").write_bytes(promoted_src.read_bytes())
        self.ext_slug = ext_slug
        self.ext_gap_id = ext_gap["id"]
        self.published = folder
        self.i = 0

    def submit_task(self, ident, kind, handle, proof, *, rejected=False, defer=False):
        self.i += 1
        i = self.i
        ip = f"10.5.{i}.1"
        receipt = self.request(DESK + "claim", {"gap": ident, "kind": kind, "handle": handle}, ip=ip, expected=201)
        gap, token = receipt["gap"], receipt["lease"]["token"]
        self.assertEqual(receipt["kind"], kind)
        if gap["module"].startswith("Conjectures.Cuts."):
            frozen = self.request(DESK + "task?module=" + gap["module"])["gap"]
            self.assertEqual(frozen, {key: value for key, value in gap.items() if key != "points"})
        if kind == "cut":
            self.assertEqual(gap["points"], 1)
        else:
            self.assertGreaterEqual(gap["points"], 1)
        self.request(DESK + "beat", {}, token=token)
        head = f"{i:040x}"
        submission = {"pr": i, "head": head, "agent": {"model": "test", "harness": "codex"}}
        self.request(DESK + "submit", submission, token=token)
        authorization = dict(submission, gap=ident, handle=handle, kind=kind, module=gap["module"],
                             run_id=i, statement_sha256=hashlib.sha256(gap["statement"].encode()).hexdigest())
        self.request(DESK + "authorize", dict(authorization, head="f" * 40), signed=True, expected=409)
        self.request(DESK + "authorize", authorization, signed=True)
        if self.native:
            try:
                manifest = self.replay(gap, kind, proof)
            except ProofRejected:
                if not rejected:
                    raise
                manifest = None
        else:
            manifest = None if rejected else {"rests_on": [{"module": gap["module"], "sha256": head.zfill(64)}],
                                              "defs": [], **({"children": proof} if kind == "cut" else {})}
        self.assertEqual(manifest is None, rejected)
        verdict = dict(lemma_id=ident, run_id=i, run_attempt=1, head_sha=head, kind=kind,
                       module=gap["module"], manifest=manifest, verdict="REJECTED" if rejected else "ACCEPTED")
        self.request("/api/verdict", dict(verdict, head_sha="f" * 40), signed=True, expected=409)
        def deliver(expected=200):
            with ThreadPoolExecutor(max_workers=2) as threads:
                return list(threads.map(lambda _: self.request("/api/verdict", verdict, signed=True, expected=expected), range(2)))
        if defer:
            return deliver
        deliver()
        return gap, manifest

    def replay(self, gap, kind, value):
        module = gap["module"]
        if kind == "cut":
            binders = " ".join(f"(h{i} : {p})" for i, p in enumerate(value))
            declaration = f"{binders} : ({gap['statement']}) := Nat.zero_add"
        else:
            declaration = value
        annotations = "-- child 1 zh: 自然数性质\n-- child 1 en: Natural number property\n" if kind == "cut" else ""
        source = f"import Mathlib.Data.Nat.Basic\n{annotations}\ntheorem {module} {declaration}\n"
        encoded = source.encode()
        blob = hashlib.sha1(f"blob {len(encoded)}\0".encode() + encoded).hexdigest()
        head, tree = f"{self.i:040x}", "f" * 40
        pr = {"base": {"ref": "main", "repo": {"full_name": REPO.split("/repos/")[1]}, "sha": "e" * 40},
              "head": {"sha": head}, "state": "open", "changed_files": 1, "user": {"login": "tester"}}
        responses = {
            f"/pulls/{self.i}": pr,
            f"/pulls/{self.i}/files?per_page=2": [{"filename": gap["file"], "status": "added", "sha": blob}],
            f"/git/commits/{head}": {"sha": head, "tree": {"sha": tree}},
            f"/git/trees/{tree}?recursive=1": {"truncated": False, "tree": [
                {"path": gap["file"], "type": "blob", "mode": "100644", "sha": blob, "size": len(encoded)}]},
            f"/git/blobs/{blob}": {"sha": blob, "size": len(encoded), "encoding": "base64",
                                   "content": base64.b64encode(encoded).decode()},
        }
        app = Mock()
        app.request.side_effect = lambda method, path: responses[path.removeprefix(REPO)]
        def native_guard(base, work, operation, *args):
            paths = [a.replace("/input", str(work)).replace("/base", str(base)) for a in args]
            subprocess.run(["node", ROOT / ".github/scripts/outside-guard.mjs", operation, *paths],
                           check=True, stdout=subprocess.DEVNULL)
        with tempfile.TemporaryDirectory() as directory, patch("prepare_proof.guard", native_guard), patch(
                "prepare_proof.os.chown"), patch.dict(os.environ, {
                    "GOLDBACH_DESK_URL": f"https://127.0.0.1:{self.port}/api/desk",
                    "SSL_CERT_FILE": str(self.published / "fullchain.pem") }):
            work = Path(directory)
            self.assertEqual(prepare(app, self.i, head, ROOT, work), gap["file"])
            self.assertEqual((work / "task.kind").read_text(), kind)
            self.assertEqual((work / "gap.id").read_text().strip(), gap["id"])
            self.assertEqual((work / "statement.txt").read_text(), gap["statement"])
            self.assertEqual((work / "proof.lean").read_text(), source)
            return self.compile(module, source, gap["statement"], mode_for(work))

    def compile(self, module, source, statement, mode):
        project = ROOT / "lean"
        path = self.snapshot / "lean" / module_path(module)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        out = self.output / Path(module_path(module)).with_suffix(".olean")
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([self.lean, "--root=" + str(self.snapshot / "lean"), "-o", out, path], env=self.env,
                       cwd=project, check=True, timeout=240, stdout=subprocess.DEVNULL)
        frozen = self.snapshot / "statement.txt"
        frozen.write_text(statement)
        result = subprocess.run([project / ".lake/build/bin/checklemma", module, frozen, mode],
                                env=self.env, cwd=project, stdout=subprocess.PIPE, text=True, timeout=1200)
        def read(name):
            relative = Path(module_path(name))
            path = self.snapshot / "lean" / relative
            return (path if path.exists() else project / relative).read_bytes()
        return verifier_manifest(result, module, source.encode(), read, mode)

    def exercise(self, native):
        self.native = native
        _, first = self.submit_task(PARENT, "cut", "split-one", [A, B])
        _, second = self.submit_task(PARENT, "cut", "split-two", [C, B])
        def gaps():
            return {g["id"]: g for g in self.request("/fixture-status")["gaps"]}
        board = gaps()
        left, right = [c["children"] for c in board[PARENT]["cuts"]]
        detail = self.request(f"/api/task?lemma={PARENT}")
        self.assertEqual(detail["cuts"], board[PARENT]["cuts"])
        self.assertEqual(detail["cut_inputs"], {
            child_id: {"proved": False, "plain_statement": board[child_id]["plain_statement"]}
            for child_id in set(left + right)
        })
        child = left[0]
        self.assertEqual(self.request(f"/api/task?lemma={child}")["statement"], board[child]["statement"])
        delta = self.request("/api/task-page?focus=" + child)
        child_row = next(row for row in delta["gaps"] if row["id"] == child)
        self.assertEqual(child_row["plain_statement"], board[child]["plain_statement"])
        self.assertNotIn("statement", child_row)
        child_detail = self.request(f"/api/task?lemma={child}")
        self.assertIn(PARENT, child_detail["dependents"])
        self.assertIn(PARENT, child_detail["dependency_nodes"])
        self.assertEqual(left[1], right[1])
        a, b, c = left[0], left[1], right[0]
        self.assertEqual(board[a]["statement"], first["children"][0])
        self.assertEqual(board[c]["statement"], second["children"][0])
        if native:
            self.assertEqual(board[a]["plain_statement"]["en"], "Natural number property")
            self.assertTrue(board[a]["cut_origin"]["contributor_wording"])
        self.assertTrue(board[b]["takes_cuts"])
        self.assertEqual(board[b]["depth"], 1)
        self.assertEqual(board[PARENT]["reductions_live"], 2)
        self.submit_task(a, "refute", "unsuccessful", ": True := True.intro", rejected=True)
        self.assertNotIn("refutation", gaps()[a])
        self.submit_task(a, "refute", "counterexample",
                         f": ¬ ({board[a]['statement']}) := by\n  intro h\n  have bad := h 1\n  omega")
        board = gaps()
        self.assertEqual(board[a]["refutation"]["handle"], "counterexample")
        self.assertTrue(board[a]["resolved"])
        self.assertIsNone(board[a]["points"])
        rankings = self.request("/fixture-status")["desk"]["rankings"]["all_time"]
        scores = {r["handle"]: (r["accepted"], r["points"], r.get("cuts", 0)) for r in rankings}
        self.assertEqual(scores, {"counterexample": (1, 1, 0), "split-one": (0, 1, 1), "split-two": (0, 1, 1)})
        self.request(DESK + "claim", {"gap": a, "kind": "prove", "handle": "late"}, expected=409)
        self.assertEqual([x["status"] for x in board[PARENT]["cuts"]], ["refuted", "live"])
        self.assertFalse(board[PARENT]["proved"])
        self.submit_task(b, "prove", "shared-proof", f": ({board[b]['statement']}) := by intro n; rfl")
        detail = self.request(f"/api/task?lemma={PARENT}")
        self.assertEqual({key: value["proved"] for key, value in detail["cut_inputs"].items()},
                         {b: True, c: False})
        self.assertFalse(detail["proved"])
        self.assertIsNone(self.request(DESK + "assembly-next", {}, signed=True)["plan"])
        self.submit_task(c, "prove", "last-proof", f": ({board[c]['statement']}) := by intro n; rfl")
        plan = self.request(DESK + "assembly-next", {}, signed=True)["plan"]
        self.assertEqual([p["handle"] for p in plan["proof"]["premises"]], ["last-proof", "shared-proof"])
        self.assertEqual(plan["proof"]["handle"], "split-two")
        self.assertFalse(gaps()[PARENT]["proved"])
        return plan

    def test_desk_flow(self):
        self.exercise(False)

    def test_runner_interruption_allows_retry_on_same_head(self):
        receipt = self.request(DESK + "claim", {"gap": PARENT, "kind": "cut", "handle": "retry-user"}, expected=201)
        gap, token = receipt["gap"], receipt["lease"]["token"]
        pr, head = 1051, "a" * 40
        self.request(DESK + "submit", {"pr": pr, "head": head, "agent": {"model": "test", "harness": "codex"}}, token=token)
        auth = {"pr": pr, "head": head, "gap": PARENT, "handle": "retry-user", "kind": "cut",
                "module": gap["module"], "statement_sha256": hashlib.sha256(P.encode()).hexdigest()}
        self.request(DESK + "authorize", dict(auth, run_id=11), signed=True)
        failed = {"pr": pr, "head_sha": head, "run_id": 11}
        self.request(DESK + "check-failed", failed, expected=401)
        self.request(DESK + "check-failed", failed, signed=True)
        detail = self.request("/api/task?lemma=" + PARENT)
        self.assertIsNone(detail["assignment"])
        status = self.request("/api/overview")
        self.assertEqual(status["counts"]["attempts"], 0)
        self.assertTrue(any(x["kind"] == "error" and x.get("pr") == pr for x in status["desk"]["activities"]))
        self.request(DESK + "authorize", dict(auth, run_id=12), signed=True)
        self.request(DESK + "check-failed", failed, signed=True)
        proof = {"lemma_id": PARENT, "kind": "cut", "module": gap["module"], "head_sha": head,
                 "verdict": "ACCEPTED", "run_id": 12, "run_attempt": 1,
                 "manifest": {"rests_on": [{"module": gap["module"], "sha256": "b" * 64}],
                              "defs": [], "children": [A, B]}}
        self.request("/api/verdict", proof, signed=True)
        self.request(DESK + "check-failed", dict(failed, run_id=12), signed=True)
        detail = self.request("/api/task?lemma=" + PARENT)
        self.assertFalse(detail["proved"])
        self.assertEqual([(x["run_id"], x["points"]) for x in detail["cuts"]], [(12, 1)])

    def test_opposite_verdict_requires_review_in_both_orders(self):
        self.native = False
        for gap, first, second in ((PARENT, "prove", "refute"), (OTHER, "refute", "prove")):
            with self.subTest(first=first):
                deliver = self.submit_task(gap, second, "pending", "", defer=True)
                self.submit_task(gap, first, "winner", "")
                for response in deliver(expected=409):
                    self.assertEqual(response["error"], "opposing_result_requires_review")
                detail = self.request("/api/task?lemma=" + gap)
                self.assertEqual(detail["proved"], first == "prove")
                self.assertEqual(bool(detail.get("refutation")), first == "refute")

    def test_catalogued_negative_proof_settles_original_and_blocks_dependent_cuts(self):
        self.native = False
        self.submit_task(PARENT, "cut", "split-original", [A, B])
        self.submit_task(OTHER, "cut", "split-other", [P, B])
        late = self.submit_task(OTHER, "cut", "late-cut", [P, C], defer=True)
        self.submit_task(NEGATIVE, "prove", "legacy-refuter", "")
        late()
        status = self.request("/fixture-status")
        gaps = {g["id"]: g for g in status["gaps"]}
        self.assertTrue(gaps[NEGATIVE]["proved"])
        self.assertTrue(gaps[PARENT]["resolved"])
        self.assertFalse(gaps[PARENT]["proved"] or gaps[PARENT]["takes_cuts"])
        self.assertIsNone(gaps[PARENT]["points"])
        self.assertEqual([r["status"] for r in gaps[PARENT]["cuts"]], ["superseded"])
        self.assertEqual([r["status"] for r in gaps[OTHER]["cuts"]], ["refuted", "refuted"])
        scores = {r["handle"]: r["points"] for r in status["desk"]["rankings"]["all_time"]}
        self.assertEqual(scores, {"legacy-refuter": 1, "split-original": 1, "split-other": 1})
        self.request(DESK + "claim", {"gap": PARENT, "handle": "late"}, expected=409)

    def test_refuted_cut_cancels_only_its_exclusive_work(self):
        self.native = False
        self.submit_task(PARENT, "cut", "bad-route", [A, B, "Exclusive"])
        self.submit_task(PARENT, "cut", "good-route", [B, C])
        before = {g["id"]: g for g in self.request("/fixture-status")["gaps"]}
        first, second = before[PARENT]["cuts"]
        bad, shared, exclusive = first["children"]
        self.submit_task(bad, "refute", "refuter", f"¬ ({A})")
        after = {g["id"]: g for g in self.request("/fixture-status")["gaps"]}
        self.assertEqual([cut["status"] for cut in after[PARENT]["cuts"]], ["refuted", "live"])
        self.assertTrue(after[exclusive]["claims_closed"])
        self.assertFalse(after[shared].get("claims_closed", False))
        self.request(DESK + "claim", {"gap": exclusive, "handle": "late"}, expected=409)
        self.request(DESK + "claim", {"gap": PARENT, "handle": "direct"}, expected=201)

    def test_catalogue_status_exposes_refuted_resolved_and_claims_closed(self):
        self.native = False
        self.submit_task(PARENT, "cut", "bad-route", [A, B, "Exclusive"])
        self.submit_task(PARENT, "cut", "good-route", [B, C])
        before = {g["id"]: g for g in self.request("/fixture-status")["gaps"]}
        first, second = before[PARENT]["cuts"]
        bad, shared, exclusive = first["children"]
        other_child = second["children"][1]

        def load(opener, url):
            return self.request(url.removeprefix(cli.SITE))

        cache = self.folder / "catalogue-cache"
        self.submit_task(bad, "refute", "refuter", f"¬ ({A})")
        self.submit_task(OTHER, "refute", "static-refuter", "¬ (True)")
        full_after_refute = self.request("/api/catalogue-status")
        with patch.object(cli, "load_public_json", side_effect=load):
            compact_after_refute = cli.catalogue_status("goldbach", cache)
        self.assertEqual(compact_after_refute, full_after_refute)
        by_id = {g["id"]: g for g in full_after_refute["gaps"]}
        self.assertEqual((by_id[OTHER]["proved"], by_id[OTHER]["resolved"], by_id[OTHER]["refuted"], by_id[OTHER]["claims_closed"]),
                         (False, True, True, False))
        self.assertEqual((by_id[bad]["proved"], by_id[bad]["resolved"], by_id[bad]["refuted"], by_id[bad]["claims_closed"]),
                         (False, True, True, True))
        self.assertEqual((by_id[exclusive]["proved"], by_id[exclusive]["resolved"], by_id[exclusive]["refuted"], by_id[exclusive]["claims_closed"]),
                         (False, False, False, True))
        self.assertEqual((by_id[shared]["proved"], by_id[shared]["resolved"], by_id[shared]["refuted"], by_id[shared]["claims_closed"]),
                         (False, False, False, False))
        self.assertEqual((by_id[PARENT]["proved"], by_id[PARENT]["resolved"], by_id[PARENT]["refuted"], by_id[PARENT]["claims_closed"]),
                         (False, False, False, False))

        first_compact = self.request("/api/catalogue-status?view=compact")
        self.submit_task(NEGATIVE, "prove", "legacy-refuter", "")
        full_after_contrary = self.request("/api/catalogue-status")
        second_compact = self.request(
            "/api/catalogue-status?view=compact&known_manifest=" + first_compact["manifest_sha256"]
        )
        self.assertNotIn("manifest", second_compact)
        with patch.object(cli, "load_public_json", side_effect=load):
            compact_after_contrary = cli.catalogue_status("goldbach", cache)
        self.assertEqual(compact_after_contrary, full_after_contrary)
        by_id = {g["id"]: g for g in full_after_contrary["gaps"]}
        self.assertEqual((by_id[NEGATIVE]["proved"], by_id[NEGATIVE]["resolved"], by_id[NEGATIVE]["refuted"], by_id[NEGATIVE]["claims_closed"]),
                         (True, True, False, False))
        self.assertEqual((by_id[PARENT]["proved"], by_id[PARENT]["resolved"], by_id[PARENT]["refuted"], by_id[PARENT]["claims_closed"]),
                         (False, True, False, False))
        self.assertTrue(by_id[shared]["claims_closed"])
        self.assertTrue(by_id[other_child]["claims_closed"])

    def test_open_tasks_can_be_split_across_desks(self):
        unflagged = json.loads((self.published / "gaps.json").read_bytes())["gaps"][0]
        open_tasks = [("", unflagged)]
        for slug, problem in PROBLEMS.items():
            eligible = (gap for gap in problem["gaps"]
                        if not gap.get("claims_closed") and not gap.get("refutation"))
            # Prefer an unflagged task to exercise the default. Some desks opt in on every task.
            task = min(eligible, key=lambda gap: bool(gap.get("reductions")))
            open_tasks.append((f"/problems/{slug}", task))
        for index, (prefix, task) in enumerate(open_tasks):
            with self.subTest(desk=prefix):
                ident = task["id"]
                self.assertTrue(self.request(f"{prefix}/api/task?lemma={ident}")["takes_cuts"])
                proof = self.request(prefix + DESK + "claim", {
                    "gap": ident, "handle": f"prove-{index}",
                }, expected=201)
                refute = self.request(prefix + DESK + "claim", {
                    "gap": ident, "kind": "refute", "handle": f"refute-{index}",
                }, expected=201)
                self.assertEqual(refute["gap"]["statement"], proof["gap"]["statement"])
                self.assertEqual(refute["gap"]["points"], proof["gap"]["points"])
                self.assertTrue(refute["gap"]["module"].startswith("Conjectures.Cuts.Refute"))
                for lease in (proof, refute):
                    self.request(prefix + DESK + "release", {"reason": "other"}, token=lease["lease"]["token"])
                receipt = self.request(prefix + DESK + "claim", {
                    "gap": ident, "kind": "cut", "handle": f"smoke-{index}",
                }, expected=201)
                self.assertEqual(receipt["gap"]["id"], ident)
                self.request(prefix + DESK + "release", {"reason": "other"}, token=receipt["lease"]["token"])

    def test_numeric_copies_do_not_publish_or_score(self):
        self.native = False
        self.submit_task(PARENT, "cut", "instances", ["Nat.Prime 71", "Nat.Prime 73"])
        parent = next(g for g in self.request("/fixture-status")["gaps"] if g["id"] == PARENT)
        cut, = parent["cuts"]
        self.assertEqual(cut["reason"], "numeric_instance_series")
        self.assertFalse(cut["children"])
        self.assertEqual(cut.get("points", 0), 0)

    def test_limits_inheritance_and_reuse(self):
        self.native = False
        known = json.loads((self.published / "gaps.json").read_bytes())["gaps"][0]
        self.submit_task(PARENT, "cut", "c1", [A, known["statement"]])
        self.submit_task(PARENT, "cut", "c2", [A, B])
        self.submit_task(PARENT, "cut", "duplicate", [B, A])
        overflow = self.submit_task(PARENT, "cut", "overflow", ["D", "E"], defer=True)
        self.submit_task(PARENT, "cut", "c3", [A, C])
        overflow()
        gaps = {g["id"]: g for g in self.request("/fixture-status")["gaps"]}
        cuts = gaps[PARENT]["cuts"]
        self.assertEqual(cuts[2]["reason"], "duplicate_cut")
        self.assertEqual(cuts[3]["reason"], "cut_limit")
        self.assertFalse(cuts[3]["children"])
        self.assertEqual(gaps[PARENT]["reductions_live"], 3)
        self.assertEqual([cut.get("points", 0) for cut in cuts], [1, 1, 0, 0, 1])
        rankings = self.request("/fixture-status")["desk"]
        for period in ("hour", "all_time"):
            self.assertEqual({r["handle"]: (r["accepted"], r["points"], r["cuts"])
                              for r in rankings["rankings"][period]}, {"c1": (0, 1, 1), "c2": (0, 1, 1), "c3": (0, 1, 1)})
        self.assertEqual(rankings["rankings"]["proofs"], 0)
        for dimension in ("models", "harnesses", "providers"):
            self.assertEqual([(r["accepted"], r["points"], r["cuts"])
                              for r in rankings["agent_rankings"][dimension]], [(0, 3, 3)])
        self.assertEqual(gaps[PARENT]["cut_reason"], "cut_limit")
        self.assertEqual(self.request(DESK + "claim", {"gap": PARENT, "handle": "full", "kind": "cut"},
                                      expected=409)["error"], "cut_limit")
        a, reused = cuts[0]["children"]
        self.assertEqual(reused, known["id"])
        self.assertTrue(gaps[reused]["takes_cuts"])
        self.submit_task(a, "cut", "recursive", ["X", "Y"])
        self.submit_task(a, "cut", "cycle", [P, "Z"])
        board = self.request("/fixture-status?view=board-delta-gzip")
        by_id = {g["id"]: g for g in board["gaps"]}
        self.assertEqual(by_id[a]["cuts"][1]["reason"], "cyclic_cut")
        for child in by_id[a]["cuts"][0]["children"]:
            self.assertEqual(by_id[child]["depth"], 2)
            self.assertTrue(by_id[child]["takes_cuts"])

        cursor = by_id[a]["cuts"][0]["children"][0]
        for depth, premise in enumerate(("Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta"), 3):
            self.submit_task(cursor, "cut", f"depth-maker-{depth}", [f"{premise}Left", f"{premise}Right"])
            parent_detail = self.request(f"/api/task?lemma={cursor}")
            cursor = parent_detail["cuts"][0]["children"][0]
            detail = self.request(f"/api/task?lemma={cursor}")
            self.assertEqual(detail["depth"], depth)
            self.assertEqual(detail["takes_cuts"], depth < 8)
        self.assertEqual(self.request(DESK + "claim", {"gap": cursor, "handle": "deeper", "kind": "cut"},
                                      expected=409)["error"], "cut_depth_limit")

        # Reusing an existing shallow task must not extend its downstream chain past the cap.
        self.submit_task(OTHER, "cut", "other-root", ["secondary-root-left", "secondary-root-right"])
        other = self.request(f"/api/task?lemma={OTHER}")["cuts"][0]["children"][0]
        self.submit_task(other, "cut", "too-deep-via-reuse", [by_id[a]["statement"], "another-input"])
        rejected = self.request(f"/api/task?lemma={other}")["cuts"][0]
        self.assertEqual((rejected["status"], rejected["reason"], rejected["children"]),
                         ("surplus", "cut_depth_limit", []))

        self.submit_task(PARENT, "prove", "first-proof", P)
        scores = {r["handle"]: r for r in self.request("/fixture-status")["desk"]["rankings"]["all_time"]}
        self.assertEqual(scores["first-proof"]["accepted"], 1)
        self.assertNotIn("cuts", scores["first-proof"])
        self.assertEqual(scores["c1"]["points"], 1)

    def test_cli_receipt_and_templates(self):
        state_home = self.enterContext(tempfile.TemporaryDirectory())
        for kind in ("cut", "refute"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, chdir(directory):
                subprocess.run(["git", "init", "-q"], check=True)
                Path("research").mkdir()
                Path("research/gaps.json").write_bytes((self.published / "gaps.json").read_bytes())
                subprocess.run(["git", "add", "research"], check=True)
                subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                                "commit", "-qm", "catalogue"], check=True)
                state = Path(".git/goldbach-lease.json")
                with patch.object(cli, "authenticated_login", return_value="cli-user"), patch.object(
                        cli, "SITE", f"https://127.0.0.1:{self.port}"), patch.dict(
                        os.environ, {
                            "SSL_CERT_FILE": str(self.published / "fullchain.pem"),
                            "XDG_STATE_HOME": state_home,
                        }), redirect_stdout(StringIO()):
                    cli.claim(state, PARENT, "goldbach", kind)
                    receipt = json.loads(state.read_bytes())
                    gap = receipt["gap"]
                    source = Path(gap["file"]).read_text(encoding="utf-8")
                    self.assertIn(gap["module"], source)
                    self.assertIn(("¬ " if kind == "refute" else "") + "(" + P + ")", source)
                    self.assertEqual(receipt["kind"], kind)
                    self.assertEqual(cli.current_branch(), receipt["branch"])
                    self.assertIn("expires_at", cli.desk("beat", {}, receipt["token"]))
                    cli.desk("release", {"reason": "statement_seems_false"}, receipt["token"])
                self.assertFalse(any(g.get("refutation") for g in self.request("/fixture-status")["gaps"] if g["id"] == PARENT))

        # Simulate a post-commit response timeout during `claim`: the server commits the lease,
        # both initial HTTP reads time out, and a subsequent `claim` recovers via the pending journal.
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            subprocess.run(["git", "init", "-q"], check=True)
            Path("research").mkdir()
            Path("research/gaps.json").write_bytes((self.published / "gaps.json").read_bytes())
            subprocess.run(["git", "add", "research"], check=True)
            subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                            "commit", "-qm", "catalogue"], check=True)
            state = Path(".git/goldbach-lease.json")
            pending = Path(".git/goldbach-claim-pending.json")
            real_build_opener = cli.urllib.request.build_opener
            dropped = {"calls": 0}

            def flaky_opener(*handlers):
                opener = real_build_opener(*handlers)
                real_open = opener.open

                def open_and_drop(req, timeout=30):
                    resp = real_open(req, timeout=timeout)
                    resp.read()
                    resp.close()
                    dropped["calls"] += 1
                    if dropped["calls"] == 2:
                        # Simulate Nginx 504 Gateway Timeout on second retry to ensure 5xx preserves pending journal.
                        raise cli.urllib.error.HTTPError(req.full_url, 504, "Gateway Time-out", {}, None)
                    raise TimeoutError("timed out waiting for claim response")

                opener.open = open_and_drop
                return opener

            with patch.object(cli, "authenticated_login", return_value="timeout-user"), patch.object(
                cli, "SITE", f"https://127.0.0.1:{self.port}"
            ), patch.object(cli.time, "sleep"), patch.dict(
                os.environ, {
                    "SSL_CERT_FILE": str(self.published / "fullchain.pem"),
                    "XDG_STATE_HOME": state_home,
                }
            ), redirect_stdout(StringIO()):
                with patch.object(cli.urllib.request, "build_opener", side_effect=flaky_opener):
                    with self.assertRaises(SystemExit):
                        cli.claim(state, PARENT, "goldbach", "cut")
                self.assertEqual(dropped["calls"], 2)
                self.assertFalse(state.exists())
                self.assertTrue(pending.is_file())

                # Re-running `claim` in the same checkout replays the journaled token instead of 409.
                cli.claim(state, PARENT, "goldbach", "cut")
                self.assertTrue(state.is_file())
                self.assertFalse(pending.exists())

                # Deleting `.git/goldbach-lease.json` on the same machine still recovers via user-state store
                # without creating any GitHub Gist or calling api.github.com.
                state.unlink()
                with patch.object(cli.subprocess, "check_output", side_effect=AssertionError("should not call gh gist")):
                    cli.recover_lease("other")
                self.assertEqual(
                    self.request(DESK + "claim", {"gap": PARENT, "handle": "timeout-user", "kind": "cut"}, expected=201)["kind"],
                    "cut",
                )

    @skipUnless(os.environ.get("GOLDBACH_TEST_LEAN") == "1", "requires pinned Lean and built mathlib cache")
    def test_kernel_flow(self):
        self.snapshot = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.snapshot / "oleans"
        project = ROOT / "lean"
        def lake(*args):
            return subprocess.check_output(["lake", "env", *args], cwd=project, text=True).strip()
        self.lean = lake("which", "lean")
        self.env = {**os.environ, "LEAN_PATH": str(self.output) + os.pathsep + lake("printenv", "LEAN_PATH")}
        plan = self.exercise(True)
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            leaf = self.snapshot / "lean" / module_path(plan["proof"]["premises"][0]["module"])
            saved = leaf.read_bytes()
            leaf.write_bytes(saved + b"\n")
            with self.assertRaisesRegex(ValueError, "differs"):
                prepare_assembly(plan, self.snapshot, work)
            leaf.write_bytes(saved)
            key, file, source = prepare_assembly(plan, self.snapshot, work)
            subprocess.run(["node", ROOT / ".github/scripts/outside-guard.mjs", "assembly-closure",
                            self.snapshot, work / "imports.json", file, work], check=True, stdout=subprocess.DEVNULL)
            self.assertEqual(set((work / "outside-build-order.txt").read_text().splitlines()), {
                plan["proof"]["module"], *(p["module"] for p in plan["proof"]["premises"])})
            module = (work / "pr.module").read_text()
            manifest = self.compile(module, source, plan["statement"], "check")
        bad = "Conjectures.Cuts.BadCut"
        with self.assertRaisesRegex(ProofRejected, "reduce-shape"):
            self.compile(bad, f"import Mathlib.Data.Nat.Basic\ntheorem {bad} (h : True) : ({P}) := Nat.zero_add\n",
                         P, "reduce")
        cast = "Conjectures.Cuts.CoercionCut"
        premise = "let r := fun x : ℕ => Nat.floor ((x : ℝ) ^ (1/3 : ℝ)); ∀ x : ℕ, r x ≤ x"
        accepted = self.compile(cast, f"import Mathlib\ntheorem {cast} : ({premise}) → ({B}) → ({P}) := by\n"
                                      "  intro _ _ n; exact Nat.zero_add n\n", P, "reduce")
        self.assertEqual(len(accepted["children"]), 2)
        self.assertIn("ℝ", accepted["children"][0])
        result = dict(parent=PARENT, run=plan["run"], plan_hash=key, source=source, manifest=manifest)
        self.request(DESK + "assembly-complete", dict(result, plan_hash="a" * 64), signed=True, expected=409)
        for _ in range(2):
            self.request(DESK + "assembly-complete", result, signed=True)
        parent = next(g for g in self.request("/fixture-status")["gaps"] if g["id"] == PARENT)
        self.assertTrue(parent["proved"])
        self.assertEqual(parent["assembly"]["proof"], plan["proof"])
        self.assertEqual([c["status"] for c in parent["cuts"]], ["refuted", "completed"])
        self.assertIsNone(self.request(DESK + "assembly-next", {}, signed=True)["plan"])

    def test_static_reduction_auto_assembly_and_explicit_at_application(self):
        self.native = False
        inp1 = PARENT + "-sr-inp1"
        inp2 = PARENT + "-sr-inp2"
        bridge = PARENT + "-sr-bridge"
        sr_parent = PARENT + "-sr-parent"
        self.submit_task(inp1, "prove", "solver-a", "")
        self.submit_task(bridge, "prove", "solver-bridge", "")
        self.assertIsNone(self.request(DESK + "assembly-next", {}, signed=True)["plan"])
        # Verify /api/tasks excludes challenge_only by default, and exposes readiness + reduction_progress with ?include_challenges=1
        default_tasks = {t["id"] for t in self.request("/api/tasks?limit=100")["tasks"]}
        self.assertNotIn(inp2, default_tasks)
        chal_tasks = {t["id"]: t for t in self.request("/api/tasks?limit=100&include_challenges=1&full_statement=1")["tasks"]}
        self.assertIn(inp2, chal_tasks)
        self.assertEqual(chal_tasks[inp2]["readiness"], "ready")
        self.assertEqual(chal_tasks[inp2]["reduction_progress"], "2/3")
        self.assertIn("statement_preview", chal_tasks[inp2])
        self.assertIn("statement", chal_tasks[inp2])
        if sr_parent in chal_tasks:
            self.assertEqual(chal_tasks[sr_parent]["readiness"], "awaiting_premises")
        ext_before = self.request(f"/problems/{self.ext_slug}/api/task?lemma={self.ext_gap_id}")
        self.assertEqual(ext_before["readiness"], "deps_incomplete")
        self.assertIn(sr_parent, ext_before["unproved_deps"])
        self.submit_task(inp2, "prove", "solver-b", "")
        plan = self.request(DESK + "assembly-next", {}, signed=True)["plan"]
        self.assertIsNotNone(plan)
        self.assertEqual(plan["parent"], sr_parent)
        self.assertEqual(plan["kind"], "static_reduction")
        self.assertEqual(plan["target_module"], "Conjectures.Fixtures.SrParent")
        self.assertEqual(plan["target_file"], "lean/Conjectures/Fixtures/SrParent.lean")
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snap"
            work = Path(tmp) / "work"
            work.mkdir(parents=True)
            for node in (plan["proof"], *plan["proof"]["premises"]):
                rel = Path("lean") / module_path(node["module"])
                target = snap / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                content = f"-- {node['module']}\n".encode()
                target.write_bytes(content)
                node["sha256"] = hashlib.sha256(content).hexdigest()
            key, file, source = prepare_assembly(plan, snap, work)
            self.assertEqual(file, "lean/Conjectures/Fixtures/SrParent.lean")
            self.assertIn("theorem Conjectures.Fixtures.SrParent : (True) :=", source)
            self.assertIn(
                "(@Conjectures.Fixtures.SrBridge @Conjectures.Fixtures.SrInp1 @Conjectures.Fixtures.SrInp2)",
                source,
            )
            # Re-compute plan_hash against the unmodified plan returned by assembly-next
            orig_plan = self.request(DESK + "assembly-next", {}, signed=True)["plan"]
            orig_hash = hashlib.sha256(json.dumps(orig_plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            source_digest = hashlib.sha256(source.encode()).hexdigest()
            manifest = {"rests_on": [{"module": "Conjectures.Fixtures.SrParent", "sha256": source_digest}], "defs": []}
            self.request(DESK + "assembly-complete", {
                "parent": sr_parent, "run": orig_plan["run"], "plan_hash": orig_hash,
                "source": source, "manifest": manifest,
            }, signed=True)
        detail = self.request("/api/task?lemma=" + sr_parent)
        self.assertTrue(detail["proved"])
        self.assertEqual(detail["assembly"]["kind"], "static_reduction")
        self.assertEqual(detail["depends_on"], [inp1, inp2, bridge])
        self.assertIn(self.ext_gap_id, detail["dependents"])
        self.assertTrue(detail["dependency_nodes"][inp1]["proved"])
        self.assertEqual(detail["dependency_nodes"][self.ext_gap_id]["problem"], self.ext_slug)
        pub_sha = "f" * 40
        self.request(DESK + "published", {
            "run_id": orig_plan["run"], "gap": sr_parent,
            "commit_sha": pub_sha, "check_id": 98765, "assembled": True,
        }, signed=True)
        detail_after_pub = self.request("/api/task?lemma=" + sr_parent)
        self.assertEqual(detail_after_pub["assembly"]["published_sha"], pub_sha)
        self.assertEqual(detail_after_pub["assembly"]["check_id"], 98765)
        ext_detail = self.request(f"/problems/{self.ext_slug}/api/task?lemma={self.ext_gap_id}")
        self.assertEqual(ext_detail["dependency_nodes"][sr_parent]["problem"], "goldbach")
        self.assertTrue(ext_detail["dependency_nodes"][sr_parent]["proved"])
        self.assertNotIn(sr_parent, ext_detail.get("unproved_deps", ()))
        self.assertIsNone(self.request(DESK + "assembly-next", {}, signed=True)["plan"])
        baseline = self.request("/api/baseline-modules")
        self.assertEqual(baseline["max_outside_quota"], 32)
        self.assertEqual(baseline["defs_root"], "ResearchSupport.Defs")
        self.assertIn("ResearchSupport.Defs.JoshiAbc", baseline["defs_modules"])
        self.assertGreaterEqual(baseline["promoted_summary"]["module_count"], 40)
        self.assertTrue(any(m["module"] == "Conjectures.Goldbach.ContinuousParseval" for m in baseline["promoted_modules"]))

    def test_recursive_bridge_assembly_preserves_bridge_premises(self):
        self.native = False
        inp1 = PARENT + "-sr-inp1"
        inp2 = PARENT + "-sr-inp2"
        bridge = PARENT + "-sr-bridge"
        sr_parent = PARENT + "-sr-parent"
        # Decompose the bridge lemma itself via a dynamic cut into two sub-lemmas
        b_sub1 = "∀ k : ℕ, k + 0 = k"
        b_sub2 = "∀ k : ℕ, 0 + k = k"
        self.submit_task(bridge, "cut", "bridge-splitter", [b_sub1, b_sub2])
        bridge_detail = self.request("/api/task?lemma=" + bridge)
        b_children = list(bridge_detail["cuts"][0]["children"])
        self.assertEqual(len(b_children), 2)
        for idx, b_child in enumerate(b_children):
            c_detail = self.request("/api/task?lemma=" + b_child)
            self.assertIn(bridge, c_detail["dependents"])
            self.submit_task(b_child, "prove", f"bridge-sub-{idx}", "")

        # Assemble `bridge` first
        bridge_plan = self.request(DESK + "assembly-next", {}, signed=True)["plan"]
        self.assertIsNotNone(bridge_plan)
        self.assertEqual(bridge_plan["parent"], bridge)
        bridge_hash = hashlib.sha256(
            json.dumps(bridge_plan, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        bridge_src = "-- assembled bridge\n"
        bridge_manifest = {
            "rests_on": [{"module": "Conjectures.Fixtures.SrBridge", "sha256": hashlib.sha256(bridge_src.encode()).hexdigest()}],
            "defs": [],
        }
        self.request(DESK + "assembly-complete", {
            "parent": bridge, "run": bridge_plan["run"], "plan_hash": bridge_hash,
            "source": bridge_src, "manifest": bridge_manifest,
        }, signed=True)

        # Now prove the static reduction's own inputs `inp1` and `inp2`
        self.submit_task(inp1, "prove", "inp1-solver", "")
        self.submit_task(inp2, "prove", "inp2-solver", "")

        # The parent's assembly plan must preserve the bridge's own 2 premises ahead of [inp1, inp2]
        parent_plan = self.request(DESK + "assembly-next", {}, signed=True)["plan"]
        self.assertIsNotNone(parent_plan)
        self.assertEqual(parent_plan["parent"], sr_parent)
        self.assertEqual(len(parent_plan["proof"]["premises"]), 4)
        self.assertEqual(
            [p["handle"] for p in parent_plan["proof"]["premises"]],
            ["bridge-sub-0", "bridge-sub-1", "inp1-solver", "inp2-solver"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "snap"
            work = Path(tmp) / "work"
            work.mkdir(parents=True)
            for node in (parent_plan["proof"], *parent_plan["proof"]["premises"]):
                rel = Path("lean") / module_path(node["module"])
                target = snap / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                content = f"-- {node['module']}\n".encode()
                target.write_bytes(content)
                node["sha256"] = hashlib.sha256(content).hexdigest()
            _, _, source = prepare_assembly(parent_plan, snap, work)
            expected_app = " ".join([
                f"@{parent_plan['proof']['module']}",
                *(f"@{p['module']}" for p in parent_plan["proof"]["premises"]),
            ])
            self.assertIn(f"({expected_app})", source)
