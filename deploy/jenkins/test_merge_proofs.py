import hashlib
import io
import json
import os
import sqlite3
import sys
import time
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from github_app import GitHubApp, RateLimited
from kernel_replay_cache import snapshot_generation
from merge_proofs import (PreparedPR, PrivateProof, ProofSnapshot, REPO, TRUST_FILES, SkipMerge, drain, git_blob, main,
                          merge, prune_snapshots, snapshot_for, sync_published_catalogue, verify_dependency)


class MergeProofTests(unittest.TestCase):
    head = "1" * 40
    main = "2" * 40
    merged = "3" * 40
    module = "Conjectures.Goldbach.Test"
    file = "lean/Conjectures/Goldbach/Test.lean"
    proof = b"verified proof bytes"

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.base = root / "base"
        research = self.base / "research"
        research.mkdir(parents=True)
        gap = {"id": "L-test", "file": self.file, "module": self.module}
        (research / "gaps.json").write_text(json.dumps({"gaps": [gap]}))
        (research / "problems.json").write_text("{}")
        self.record = {
            "lemma_id": gap["id"], "head_sha": self.head, "verdict": "ACCEPTED", "run_id": 1,
            "manifest": {"rests_on": [
                {"module": self.module, "sha256": hashlib.sha256(self.proof).hexdigest()},
            ], "defs": []},
        }
        self.pr = {"state": "open", "draft": False, "mergeable": True, "merged": False, "changed_files": 1,
                   "head": {"sha": self.head},
                   "base": {"ref": "main", "sha": self.main, "repo": {"full_name": REPO.removeprefix("/repos/")}}}

    @unittest.skipUnless(os.name == "posix", "uses the Jenkins snapshot filesystem")
    def test_catalogue_preserves_generation_only_after_trusted_inputs_match(self):
        from merge_proofs import APP_ID

        store = self.base.parent
        current = store / "current"
        current.symlink_to(self.base)
        (self.base / "lean").mkdir()
        sources = {"research/gaps.json": b'{"gaps":[]}', "research/problems.json": b"{}"}
        for name in TRUST_FILES:
            (self.base / "lean" / name).write_bytes(b"locked")
            sources["lean/" + name] = b"locked"
        app = Mock()
        app.request.side_effect = lambda method, path: (
            {"merge_base_commit": {"sha": self.main}} if "/compare/" in path else
            {"check_runs": [{"name": "Goldbach CI / catalogue release", "head_sha": self.main,
                             "conclusion": "success", "app": {"id": APP_ID}}]})
        health = json.dumps({"status": "ok", "catalogue_revision": self.main}).encode()
        with patch("merge_proofs.urlopen", side_effect=lambda *a, **kw: io.BytesIO(health)), \
             patch("merge_proofs.catalogue_sources", return_value=sources):
            sources["lean/CheckLemma.lean"] = b"new checker"
            with self.assertRaisesRegex(ValueError, "new Lean baseline"):
                sync_published_catalogue(app, store)
            self.assertEqual(current.resolve(), self.base)
            sources["lean/CheckLemma.lean"] = b"locked"
            with patch("merge_proofs.inherit_proof_generation", side_effect=OSError("cannot write marker")), \
                 self.assertRaises(OSError):
                sync_published_catalogue(app, store)
            self.assertEqual(current.resolve(), self.base)
            sync_published_catalogue(app, store)
        self.assertNotEqual(current.resolve(), self.base)
        self.assertEqual(snapshot_generation(current.resolve()), snapshot_generation(self.base))
        self.assertEqual((current / "research/gaps.json").read_bytes(), sources["research/gaps.json"])
        self.assertNotEqual((self.base / "research/gaps.json").read_bytes(), sources["research/gaps.json"])

    def test_merge_uses_verified_head_and_squash(self):
        app = Mock()
        current_main = {"object": {"sha": "4" * 40}}
        app.request.side_effect = [[{"filename": self.file, "status": "added"}],
                                   current_main, current_main,
                                   {"merged": True, "sha": self.merged},
                                   {"sha": self.merged, "parents": [{"sha": current_main["object"]["sha"]}]}]
        # GitHub may still be computing mergeability. The SHA-bound merge endpoint
        # can decide after the worker has checked the files and dependency hashes.
        with patch("merge_proofs.pull_request", return_value=self.pr | {"mergeable": None}), \
             patch("merge_proofs.revision_tree", return_value={}) as tree, \
             patch("merge_proofs.verify_dependency"), \
             patch("merge_proofs.metadata", return_value={"sha": git_blob(self.proof)}), \
             patch("merge_proofs.proven_content", return_value=self.proof):
            self.assertEqual(merge(app, 55, self.head, self.record, self.base),
                             (self.merged, self.file, self.proof))
        app.request.assert_any_call("PUT", REPO + "/pulls/55/merge",
                                       {"sha": self.head, "merge_method": "squash"})
        tree.assert_called_once_with(app, current_main["object"]["sha"])

    def test_pr_changed_after_preflight_is_not_merged(self):
        prepared = PreparedPR(self.file, {}, self.proof, None)
        app = Mock()
        app.request.return_value = {"object": {"sha": self.main}}
        with patch("merge_proofs.revision_tree", return_value={}), patch("merge_proofs.verify_dependency"), \
             patch("merge_proofs.pull_request", return_value=self.pr | {"head": {"sha": self.merged}}), \
             self.assertRaisesRegex(ValueError, "changed before its merge"):
            merge(app, 55, self.head, self.record, self.base, prepared=prepared)
        self.assertTrue(all(call.args[0] == "GET" for call in app.request.call_args_list))

    def test_squash_on_an_unexpected_parent_rechecks_dependencies(self):
        prepared = PreparedPR(self.file, {}, self.proof, None)
        current = {"object": {"sha": self.main}}
        app = Mock()
        app.request.side_effect = [current, current, {"merged": True, "sha": self.merged},
                                   {"sha": self.merged, "parents": [{"sha": self.head}]}]
        def verify(tree, *args):
            if "changed" in tree:
                raise ValueError("changed pinned file")
        with patch("merge_proofs.revision_tree", side_effect=[{}, {"changed": True}]) as trees, \
             patch("merge_proofs.pull_request", return_value=self.pr), patch("merge_proofs.verify_dependency", verify), \
             patch("merge_proofs.metadata", return_value={"sha": git_blob(self.proof)}), \
             self.assertRaisesRegex(ValueError, "changed pinned"):
            merge(app, 55, self.head, self.record, self.base, prepared=prepared)
        self.assertEqual([call.args[1] for call in trees.call_args_list], [self.main, self.merged])

    def test_mixed_batch_combines_independent_uploads_and_preserves_competing_pr_order(self):
        store = self.base.parent
        (store / "current").symlink_to(self.base)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        def upload(path):
            return PrivateProof(path, {}, hashlib.sha256(self.proof).hexdigest(), self.proof, "alice",
                                "alice@example.org", "Proof")
        items = {1: upload("lean/Conjectures/Goldbach/A.lean"), 2: PreparedPR(self.file, {}, self.proof, None),
                 3: upload("lean/Conjectures/Goldbach/C.lean"), 4: upload(self.file)}
        jobs = [(n, 55 if n == 2 else 0, self.head, json.dumps(self.record | {"kind": "cut"}), 0) for n in items]
        def publish(repo, app, tasks, base, dry_run):
            return {n: (self.merged, item.path, item.content) for n, item in tasks}
        with patch("merge_proofs.eligible", return_value=jobs), \
             patch("merge_proofs.preflight", side_effect=lambda job, *args: items[job.id]), \
             patch("merge_proofs.ProofGit"), patch("merge_proofs.private_batch", side_effect=publish) as batch, \
             patch("merge_proofs.merge", return_value=(self.merged, self.file, self.proof)), \
             patch("merge_proofs.publish_main_check"):
            drain(db, Mock(), store, 1)
        self.assertEqual([n for n, _ in batch.call_args.args[2]], [1, 3])
        self.assertEqual(db.execute("SELECT job_id FROM proof_merges ORDER BY job_id").fetchall(), [(1,), (2,), (3,)])

    def test_sixteen_proofs_switch_once_and_a_replay_reuses_the_snapshot(self):
        store = self.base.parent
        current = store / "current"
        current.symlink_to(self.base)
        old_index = {"Conjectures.Goldbach.Old": "0" * 64}
        (self.base / "verified-imports.json").write_text(json.dumps(old_index))
        (self.base / "PROOF_MERGE_REVISION").write_text(self.main)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        rows = [(n, n, self.head, json.dumps(self.record | {"run_id": n}), 0) for n in range(1, 17)]
        def proof(n):
            return f"{n:040x}", f"lean/Conjectures/Goldbach/Test{n}.lean", f"-- proof {n}\n".encode()

        def accept(app, number, head, record, base, *, additions, **kwargs):
            self.assertEqual(current.resolve(), self.base)
            self.assertEqual(db.execute("SELECT count(*) FROM proof_merges").fetchone(), (0,))
            if number > 1:
                _, path, content = proof(number - 1)
                self.assertFalse((base / path).exists())
                entry = {"type": "blob", "mode": "100644", "sha": git_blob(content)}
                verify_dependency({path: entry}, base, path, hashlib.sha256(content).hexdigest(), additions)
            return proof(number)

        with patch("merge_proofs.eligible", return_value=rows), patch("merge_proofs.prepare_pr"), \
             patch("merge_proofs.merge", side_effect=accept) as action, \
             patch("merge_proofs.snapshot_for", wraps=snapshot_for) as copies, \
             patch("merge_proofs.os.replace", wraps=os.replace) as switches:
            drain(db, Mock(), store, 1)
            active = current.resolve()
            action.side_effect = lambda app, n, *args, **kwargs: proof(n)
            drain(db, Mock(), store, 1)
            copies.assert_called_once_with(store, self.base, proof(16)[0], proof_only=True)
            switches.assert_called_once()
            self.assertEqual(current.resolve(), active)
        index = json.loads((active / "verified-imports.json").read_bytes())
        self.assertEqual(len(index), 17)
        for n in range(1, 17):
            revision, path, content = proof(n)
            self.assertEqual((active / path).read_bytes(), content)
            self.assertEqual(index[f"Conjectures.Goldbach.Test{n}"], hashlib.sha256(content).hexdigest())
            self.assertEqual(db.execute("SELECT state,revision FROM proof_merges WHERE job_id=?", (n,)).fetchone(),
                             ("merged", revision))
        self.assertEqual((active / "PROOF_MERGE_REVISION").read_text().strip(), proof(16)[0])
        self.assertEqual(json.loads((self.base / "verified-imports.json").read_bytes()), old_index)
        self.assertEqual((self.base / "PROOF_MERGE_REVISION").read_text(), self.main)
        self.assertEqual(db.execute("SELECT count(*) FROM proof_sibling_queue").fetchone(), (16,))

    def test_pr_dependency_from_pending_snapshot_must_match_trusted_digest_and_git(self):
        dependency = "Conjectures.Goldbach.Earlier"
        path = "lean/Conjectures/Goldbach/Earlier.lean"
        content = b"-- earlier verified proof"
        digest = hashlib.sha256(content).hexdigest()
        prepared = PreparedPR(self.file, {dependency: digest}, self.proof, None)
        tree = {}
        for name in TRUST_FILES:
            pinned = self.base / "lean" / name
            pinned.parent.mkdir(exist_ok=True)
            pinned.write_bytes(b"pinned")
            tree["lean/" + name] = {"type": "blob", "mode": "100644", "sha": git_blob(b"pinned")}
        app = Mock()
        app.request.return_value = {"object": {"sha": self.main}}
        tree[path] = {"type": "blob", "mode": "100644", "sha": git_blob(content)}
        with patch("merge_proofs.revision_tree", return_value=tree):
            result = merge(app, 1, self.head, self.record, self.base, prepared=prepared, dry_run=True,
                           additions={path: content})
            self.assertEqual(result, (None, self.file, self.proof))
            with self.assertRaisesRegex(ValueError, "changed in the Jenkins baseline"):
                merge(app, 1, self.head, self.record, self.base, prepared=prepared,
                      additions={path: b"wrong"})
            tree[path]["sha"] = self.head
            with self.assertRaisesRegex(ValueError, "changed on main"):
                merge(app, 1, self.head, self.record, self.base, prepared=prepared, additions={path: content})
        self.assertFalse((self.base / path).exists())
        self.assertTrue(all(call.args[0] == "GET" for call in app.request.call_args_list))

    def test_mixed_outcomes_and_rate_limit_publish_only_the_successful_prefix(self):
        store = self.base.parent
        (store / "current").symlink_to(self.base)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        jobs = [(n, n, self.head, json.dumps(self.record | {"run_id": n}), 0) for n in range(1, 7)]
        first = self.merged, self.file, self.proof
        second = self.head, self.file.replace("Test.", "Second."), b"second"
        actions = [first, SkipMerge("closed PR"), (self.main, self.file, b"conflicts"), second,
                   RateLimited(int(time.time()) + 60)]
        with patch("merge_proofs.eligible", return_value=jobs), patch("merge_proofs.prepare_pr"), \
             patch("merge_proofs.merge", side_effect=actions), patch("merge_proofs.snapshot_for", wraps=snapshot_for) as copies:
            with self.assertRaises(RateLimited):
                drain(db, Mock(), store, 1)
            copies.assert_called_once()
        active = (store / "current").resolve()
        self.assertEqual((active / self.file).read_bytes(), self.proof)
        self.assertEqual((active / second[1]).read_bytes(), second[2])
        self.assertEqual(db.execute("SELECT job_id,state FROM proof_merges ORDER BY job_id").fetchall(),
                         [(1, "merged"), (2, "skipped"), (3, "retry"), (4, "merged")])
        self.assertEqual(db.execute("SELECT job_id FROM proof_sibling_queue ORDER BY job_id").fetchall(), [(1,), (4,)])

    def test_index_only_repair_reuses_source_inode(self):
        store = self.base.parent
        (store / "current").symlink_to(self.base)
        source = self.base / self.file
        source.parent.mkdir(parents=True)
        source.write_bytes(self.proof)
        batch = ProofSnapshot(self.base)
        batch.add(self.merged, self.file, self.proof)
        batch.publish(store)
        current = (store / "current").resolve()
        self.assertTrue((current / self.file).samefile(source))
        self.assertEqual(json.loads((current / "verified-imports.json").read_bytes()),
                         {self.module: hashlib.sha256(self.proof).hexdigest()})
        self.assertFalse((self.base / "verified-imports.json").exists())

    def test_generated_modules_follow_the_official_kind_and_head(self):
        for kind, prefix in (("prove", "Task"), ("cut", "Cut"), ("refute", "Refute")):
            module = "Conjectures.Cuts." + prefix + "a" * 24
            path = "lean/" + module.replace(".", "/") + ".lean"
            record = dict(self.record, kind=kind, module=module, manifest={
                "rests_on": [{"module": module, "sha256": hashlib.sha256(self.proof).hexdigest()}], "defs": []})
            app = Mock()
            app.request.return_value = {"object": {"sha": self.main}}
            with self.subTest(kind=kind), patch("merge_proofs.verify_dependency"), patch(
                    "merge_proofs.revision_tree", return_value={path: {"mode": "100644", "sha": git_blob(self.proof)}}), patch("merge_proofs.pull_request", return_value={
                    **self.pr, "merged": True, "merge_commit_sha": self.merged}), patch(
                    "merge_proofs.proven_content", return_value=self.proof) as content, patch(
                    "merge_proofs.metadata", return_value={"sha": git_blob(self.proof)}):
                self.assertEqual(merge(app, 55, self.head, record, self.base), (self.merged, path, self.proof))
                self.assertEqual(content.call_args.args[1], path)
                with self.assertRaises(SkipMerge):
                    merge(app, 55, self.head, dict(record, kind="refute" if kind == "cut" else "cut"), self.base)

    def test_existing_path_on_main_blocks_old_pull_request(self):
        app = Mock()
        app.request.side_effect = [[{"filename": self.file, "status": "added"}],
                                   {"object": {"sha": "4" * 40}}]
        with patch("merge_proofs.pull_request", return_value=self.pr), \
             patch("merge_proofs.proven_content", return_value=self.proof), \
             patch("merge_proofs.revision_tree", return_value={self.file: {}}), \
             self.assertRaisesRegex(SkipMerge, "already exists on main"):
            merge(app, 55, self.head, self.record, self.base)
        self.assertTrue(all(call.args[0] == "GET" for call in app.request.call_args_list))

    def test_changed_head_and_extra_files_never_merge(self):
        for pr, extra_files in ((self.pr | {"head": {"sha": self.merged}}, []),
                                (self.pr | {"changed_files": 2}, [{"filename": self.file},
                                                                {"filename": "lakefile.toml"}])):
            with self.subTest(pr=pr):
                app = Mock()
                app.request.return_value = extra_files
                with patch("merge_proofs.pull_request", return_value=pr), self.assertRaises(SkipMerge):
                    merge(app, 55, self.head, self.record, self.base)
                self.assertTrue(all(call.args[0] == "GET" for call in app.request.call_args_list))

    def test_only_delivered_official_success_enters_queue_once(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE ci_jobs (id, pr, sha, kind);
            CREATE TABLE desk_runs (job_id, run_id);
            CREATE TABLE desk_outbox (run, attempt, payload, delivered);
            CREATE TABLE jenkins_dispatches (job_id, result);
        """)
        for number, kind, verdict, delivered, result in (
            (1, "authoritative", "ACCEPTED", 1, "SUCCESS"),
            (2, "authoritative", "ACCEPTED", 0, "SUCCESS"),
            (3, "advisory", "ACCEPTED", 1, "SUCCESS"),
            (4, "authoritative", "REJECTED", 1, "FAILURE"),
            (5, "authoritative", "ACCEPTED", 1, "ABORTED"),
        ):
            db.execute("INSERT INTO ci_jobs VALUES (?, ?, ?, ?)", (number, number + 50, self.head, kind))
            db.execute("INSERT INTO desk_runs VALUES (?, ?)", (number, number))
            db.execute("INSERT INTO desk_outbox VALUES (?, 1, ?, ?)",
                       (number, json.dumps(self.record | {"verdict": verdict}), delivered))
            db.execute("INSERT INTO jenkins_dispatches VALUES (?, ?)", (number, result))
        self.enterContext(patch("merge_proofs.prepare_pr"))
        store = self.base.parent
        (store / "current").symlink_to(self.base)
        with patch("merge_proofs.merge", return_value=(self.merged, self.file, self.proof)) as action, \
             patch("merge_proofs.snapshot_for", wraps=snapshot_for) as publish:
            drain(db, Mock(), store, 1)
            drain(db, Mock(), store, 1)
        self.assertEqual(action.call_count, 1)
        self.assertEqual(db.execute("SELECT job_id FROM proof_sibling_queue").fetchall(), [(1,)])
        self.assertEqual(action.call_args.args[1], 51)
        publish.assert_called_once_with(store, self.base, self.merged, proof_only=True)

    def publisher_args(self, store):
        return ["merge_proofs.py", "--database", str(store / "queue.db"), "--store", str(store),
                "--private-key", "unused", "--first-job-id", "1", "--schedule-dir", str(store)]

    def test_backlog_runs_in_batches_and_rechecks_for_new_deliveries_after_publication(self):
        store = self.base.parent
        (store / "current").symlink_to(self.base)
        db = sqlite3.connect(store / "queue.db")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE ci_jobs (id INTEGER PRIMARY KEY, pr, sha, kind);
            CREATE TABLE desk_runs (job_id, run_id);
            CREATE TABLE desk_outbox (run, attempt, payload, delivered);
            CREATE TABLE jenkins_dispatches (job_id, result);
            CREATE TABLE proof_merges (job_id INTEGER PRIMARY KEY, state, revision, attempts, retry_at);
        """)
        with db:
            for job in range(1, 20):
                db.execute("INSERT INTO ci_jobs VALUES (?, ?, ?, 'authoritative')", (job, job, self.head))
                db.execute("INSERT INTO desk_runs VALUES (?, ?)", (job, job))
                db.execute("INSERT INTO jenkins_dispatches VALUES (?, 'SUCCESS')", (job,))
                db.execute("INSERT INTO desk_outbox VALUES (?, 1, ?, ?)",
                           (job, json.dumps(self.record | {"kind": "cut", "run_id": job}), job != 18))
            db.execute("INSERT INTO proof_merges VALUES (19, 'retry', NULL, 1, ?)", (time.time() + 3600,))
        app = self.enterContext(patch("merge_proofs.GitHubApp")).return_value
        app.app_request.return_value = {"permissions": {"contents": "write", "checks": "write"}}
        self.enterContext(patch("merge_proofs.sync_published_catalogue"))
        # All 16 workers must reach the real shared client's GET transport together.
        client = GitHubApp("unused", parallel_reads=True)
        client.token, client.expires_at = "test-token", time.time() + 3600
        gate = Barrier(16, timeout=5)

        def respond(request, timeout):
            if int(request.full_url.rsplit("/", 1)[-1]) <= 16:
                gate.wait()
            return io.BytesIO(b"{}")

        self.enterContext(patch("github_app.urlopen", side_effect=respond))
        def prepare(app, number, *args):
            client.request("GET", f"/pulls/{number}")
            return Mock()

        self.enterContext(patch("merge_proofs.prepare_pr", side_effect=prepare))
        merge_one = self.enterContext(patch("merge_proofs.merge", return_value=(self.merged, self.file, self.proof)))
        registrar = Mock()
        self.enterContext(patch.dict(sys.modules, register_proof_imports=registrar))
        registrar.pending_imports.return_value = False
        self.enterContext(patch.object(sys, "argv", self.publisher_args(store)))
        marker = store / "next"
        main()
        self.assertEqual([call.args[1] for call in merge_one.call_args_list], list(range(1, 17)))
        self.assertTrue(marker.is_file())
        marker.unlink()

        def late_delivery(_):
            with db:
                db.execute("UPDATE desk_outbox SET delivered=1 WHERE run=18")
            return True

        registrar.pending_imports.side_effect = late_delivery
        main()
        self.assertEqual(merge_one.call_count, 17)
        self.assertTrue(marker.is_file())
        marker.unlink()
        main()
        self.assertEqual([call.args[1] for call in merge_one.call_args_list], list(range(1, 19)))
        self.assertFalse(marker.exists())
        self.assertEqual(db.execute("SELECT count(*) FROM proof_merges WHERE state='merged'").fetchone(), (18,))

    def test_rate_limit_defers_subsequent_timer_runs_until_github_allows_retry(self):
        store = self.base.parent
        retry_at = int(time.time()) + 300
        with patch.object(sys, "argv", self.publisher_args(store)), \
             patch("merge_proofs.run_batch", side_effect=[RateLimited(retry_at), True]) as run:
            main()
            main()
            run.assert_called_once()
            self.assertEqual((store / "cooldown").stat().st_mtime, retry_at)
            self.assertFalse((store / "next").exists())
            os.utime(store / "cooldown", (1, 1))
            main()
            self.assertEqual(run.call_count, 2)
            self.assertTrue((store / "next").exists())

    def test_prune_snapshots_preserves_current_recent_and_young_directories(self):
        store = Path(self.enterContext(TemporaryDirectory()))
        now = 1_700_000_000

        def make_snapshot(idx, age):
            folder = store / f"{idx:040x}-stage-snap{idx}"
            folder.mkdir()
            (folder / "marker").write_text("ok")
            mtime = now - age
            os.utime(folder, (mtime, mtime))
            return folder

        oldest_active = make_snapshot(1, 20_000)
        (store / "current").symlink_to(oldest_active)
        expired_a = make_snapshot(2, 19_000)
        expired_b = make_snapshot(3, 18_000)
        young_beyond_keep = make_snapshot(4, 1_800)  # rank 3, but < 3h window: must be preserved
        recent_a = make_snapshot(5, 1_200)  # rank 2: preserved by keep_recent=2
        recent_b = make_snapshot(6, 600)    # rank 1: preserved by keep_recent=2
        in_flight_stage = store / "stage-inflight"
        in_flight_stage.mkdir()

        removed = prune_snapshots(store, keep_recent=2, min_age_seconds=10_800, max_delete=1, now=now)
        self.assertEqual(removed, 1)
        self.assertFalse(expired_a.exists())
        self.assertTrue(expired_b.exists())  # respected max_delete=1
        self.assertTrue(oldest_active.exists())  # current symlink target never deleted

        removed_second = prune_snapshots(store, keep_recent=2, min_age_seconds=10_800, max_delete=5, now=now)
        self.assertEqual(removed_second, 1)
        self.assertFalse(expired_b.exists())
        self.assertTrue(young_beyond_keep.exists())
        self.assertTrue(recent_a.exists())
        self.assertTrue(recent_b.exists())
        self.assertTrue(in_flight_stage.exists())

    @unittest.skipUnless(os.name == "posix", "uses the Jenkins snapshot filesystem")
    def test_assembled_proof_publishes_to_main_snapshot_and_verified_imports(self):
        from assemble import enqueue_assembly_publication

        store = self.base.parent
        current = store / "current"
        current.symlink_to(self.base)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        asm_source = (
            "import Mathlib\nimport Conjectures.Goldbach.Child1\n\n"
            "-- goldbach-assembled-proof\n"
            "theorem Conjectures.Goldbach.Test : (True) :=\n  @Conjectures.Goldbach.Child1\n"
        )
        asm_digest = hashlib.sha256(asm_source.encode()).hexdigest()
        child_digest = "c" * 64
        plan = {
            "parent": "L-test",
            "run": 1_000_000_042,
            "kind": "static_reduction",
            "target_module": self.module,
            "target_file": self.file,
            "statement": "True",
            "proof": {"handle": "bridge-author", "premises": [{"handle": "child-solver"}]},
        }
        result = {
            "parent": "L-test",
            "run": 1_000_000_042,
            "plan_hash": "9" * 64,
            "source": asm_source,
            "manifest": {
                "rests_on": [
                    {"module": self.module, "sha256": asm_digest},
                    {"module": "Conjectures.Goldbach.Child1", "sha256": child_digest},
                ],
                "defs": [],
            },
        }
        enqueue_assembly_publication(db, plan, result)

        def fake_batch(repo, app, tasks, base, dry_run):
            self.assertEqual(len(tasks), 1)
            key, item = tasks[0]
            self.assertEqual(item.path, self.file)
            self.assertIn("@bridge-author", item.message)
            self.assertIn("@child-solver", item.message)
            return {key: (self.merged, item.path, item.content)}

        with patch("merge_proofs.eligible", return_value=[]), \
             patch("merge_proofs.ProofGit"), \
             patch("merge_proofs.private_batch", side_effect=fake_batch), \
             patch("merge_proofs.publish_main_check", return_value=777), \
             patch("merge_proofs.report_published") as rep:
            drain(db, Mock(), store, 1, desk_url="https://example.test/api/desk", desk_secret=b"sec")

        self.assertEqual((current / self.file).read_text(), asm_source)
        verified = json.loads((current / "verified-imports.json").read_text())
        self.assertEqual(verified[self.module], asm_digest)
        rep.assert_called_once_with(
            "https://example.test/api/desk", b"sec",
            run_id=1_000_000_042, gap="L-test", commit_sha=self.merged, check_id=777, assembled=True,
        )
        state, rev = db.execute("SELECT state, revision FROM assembly_publications").fetchone()
        self.assertEqual((state, rev), ("merged", self.merged))
        self.assertEqual(db.execute("SELECT count(*) FROM proof_sibling_queue").fetchone()[0], 1)
