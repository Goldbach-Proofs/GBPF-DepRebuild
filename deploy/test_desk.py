import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from deploy import github_identity, reductions
from deploy.desk import Desk, erdos_numbered_questions, erdos_tasks, NO_RESEARCH_DEADLINE, RECOVER_FAILURE_IP_LIMIT, _RECOVER_FAILURES, fleet_pass
from tools import goldbach as cli

GAPS = [
    {"id": f"L-goldbach-{i:03}", "statement": f"True {-i}"}
    for i in range(1, 6)
]
SECRET = b"test-secret"
BASE = "/api/desk/"
START = 1_000_000


class DeskTests(unittest.TestCase):
    def setUp(self):
        _RECOVER_FAILURES.clear()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": folder, "GOLDBACH_CUTS_ENABLED": "1"}))
        self.db = Path(folder) / "verdicts.sqlite3"
        self.desk = Desk(self.db, GAPS, SECRET)

    def test_original_question_claim_and_freeze(self):
        ident = "L-erdos-p33"
        problem = {"gaps": [], "original_questions": {ident: {"question": "Determine the infimum."}}}
        self.desk = Desk(self.db, erdos_tasks(problem), SECRET, slug="erdos")
        claim = {"gap": ident, "handle": "Alice"}
        code, receipt = self.request("claim", claim)
        self.assertEqual(code, 201)
        self.assertIn(ident, receipt["answer_review"]["proposal_url"])
        token = receipt["lease"]["token"]
        self.assertEqual(self.request("claim", {**claim, "kind": "refute"})[1]["error"], "answer_review_required")
        self.assertEqual(self.submit(token)[1]["error"], "answer_review_required")
        self.assertEqual(self.request("submit", {"source_sha256": "a" * 64}, token=token)[1]["error"], "answer_review_required")

        problem["gaps"].append({"id": ident, "statement": "(3 : Nat) = 3", "module": "Conjectures.Erdos.P33"})
        tasks = erdos_tasks(problem)
        self.assertEqual(tasks, problem["gaps"])
        self.desk = Desk(self.db, tasks, SECRET, slug="erdos")
        self.assertEqual(self.submit(token)[1]["error"], "reclaim_frozen_target")
        self.assertEqual(self.request("release", {}, token=token)[0], 200)
        code, receipt = self.request("claim", claim)
        self.assertEqual(code, 201)
        self.assertNotIn("answer_review", receipt)
        self.assertEqual(self.submit(receipt["lease"]["token"])[0], 200)

    def test_revised_original_keeps_old_lease_and_has_one_numbered_row(self):
        ident = "L-erdos-p32"
        latest = ident + "-v2"
        first = {"id": ident, "statement": "(3 : Nat) = 3", "module": "Conjectures.Erdos.P32"}
        problem = {"gaps": [first], "original_questions": {ident: {"question": "Three questions"}}}
        self.desk = Desk(self.db, erdos_tasks(problem), SECRET, slug="erdos")
        code, receipt = self.request("claim", {"gap": ident, "handle": "Alice"})
        self.assertEqual(code, 201)
        old_hash = self.desk.statement_hashes[ident]
        problem["original_questions"][ident]["statement_revisions"] = [latest]
        with self.assertRaises(ValueError):
            erdos_tasks(problem)
        problem["gaps"].append({**first, "id": latest, "statement": "(3 : Nat) = 3 ∧ True",
                                "module": "Conjectures.Erdos.P32V2"})
        self.desk = Desk(self.db, erdos_tasks(problem), SECRET, slug="erdos")
        self.assertEqual(list(erdos_numbered_questions(problem)), [latest])
        self.assertEqual(self.desk.statement_hashes[ident], old_hash)
        self.assertNotEqual(self.desk.statement_hashes[latest], old_hash)
        self.assertEqual(self.request("claim", {"gap": ident, "handle": "Bob"})[1]["error"], "claims_closed")
        self.assertEqual(self.submit(receipt["lease"]["token"])[0], 200)
        self.assertEqual(self.request("claim", {"gap": latest, "handle": "Bob"})[0], 201)

    def test_parallel_shortlists_distribute_and_count_other_attempts(self):
        ids = [gap["id"] for gap in GAPS]
        self.desk.gaps = {g["id"]: {**g, "parallel": True} for g in GAPS}

        def claim_one(i):
            return self.request("claim", {"handle": f"agent-{i}", "candidates": ids},
                                ip=f"10.{i}.1.1")

        with ThreadPoolExecutor(max_workers=12) as workers:
            receipts = list(workers.map(claim_one, range(100)))
        self.assertTrue(all(code == 201 for code, _ in receipts), [r for r in receipts if r[0] != 201])
        for gap in ids:
            loads = sorted(r["active_claims"] for _, r in receipts if r["gap"]["id"] == gap)
            self.assertEqual(loads, list(range(20)))
        first = receipts[0][1]
        self.assertEqual(self.submit(first["lease"]["token"])[0], 200)
        with self.desk.transaction() as conn:
            self.assertEqual(self.desk.claim_counts(conn, START)[first["gap"]["id"]], (19, 1))

    def test_legacy_skirt_cut_resolves_migrated_import(self):
        task = "L-goldbach-cut-2227bc30cdcedfaeb5f95979"
        statement = "∀ n : ℕ, n = n"
        module = "Conjectures.Cuts.Task2227bc30cdcedfaeb5f95979"
        legacy = "PEqualNP.Outside.L_goldbach_skirt_paired_annulus_kernel"
        canonical = "Conjectures.Goldbach.SkirtPairedAnnulusKernel"
        descriptor = {
            "id": task, "statement": statement, "module": module,
            "file": "lean/Conjectures/Cuts/Task2227bc30cdcedfaeb5f95979.lean",
            "imports": [legacy],
        }
        stored = json.dumps(descriptor)
        with self.desk.transaction(write=True) as conn:
            conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (task, stored))
            conn.execute("INSERT INTO reductions VALUES (1, ?, ?, 'live', NULL)",
                         (GAPS[0]["id"], "Conjectures.Cuts.TestParent"))
            conn.execute("INSERT INTO cut_premises VALUES (1, 1, ?)", (task,))
            conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (task, START))
            detail = next(self.desk.research_gaps(conn, task))
        self.assertEqual(detail["imports"], [canonical])
        self.assertEqual(detail["statement"], statement)

        code, receipt = self.request("claim", {"gap": task, "handle": "legacy-cut-test"})
        self.assertEqual(code, 201, receipt)
        self.assertEqual(receipt["gap"]["imports"], [canonical])
        resolved = self.desk.resolve_module(module)["gap"]
        self.assertEqual(resolved, {**descriptor, "imports": [canonical], "parallel": True})
        with self.desk.transaction() as conn:
            row = conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (task,)).fetchone()
        self.assertEqual(row[0], stored)

    def test_challenges_require_explicit_claim(self):
        self.desk.gaps = {g["id"]: {**g, "challenge_only": True} for g in GAPS}
        automatic = {"handle": "alice"}
        self.assertEqual(self.request("claim", automatic)[0], 409)
        self.desk.gaps[GAPS[2]["id"]]["challenge_only"] = False
        code, result = self.request("claim", automatic)
        self.assertEqual(code, 201)
        self.assertEqual(result["gap"]["id"], GAPS[2]["id"])
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": GAPS[0]["id"]})[0], 201)

    def test_sibling_lookup_uses_frozen_prove_leases_and_requires_signature(self):
        gap = GAPS[0]["id"]
        with self.desk.transaction(write=True) as conn:
            for i, (pr, head, kind, statement, verdict) in enumerate([
                (10, "1", "prove", "frozen", "ACCEPTED"), (11, "2", "prove", "frozen", None),
                (12, "3", "prove", "old", None), (13, "4", "cut", "frozen", None),
                (0, "5", "prove", "frozen", None), (14, "6", "prove", "frozen", "ACCEPTED"),
                # Neither an older accepted head nor another frozen statement certifies head 2.
                (11, "7", "prove", "frozen", "ACCEPTED"), (11, "2", "prove", "old", "ACCEPTED"),
            ], 1):
                conn.execute("""INSERT INTO goldbach_leases
                    (token_hash,gap,handle,ip_key,statement_sha256,claimed_at,expires_at,
                     absolute_expires_at,pr,head,run_id,kind,verdict,finished_at)
                    VALUES (?,?,?,?,?,1,2,2,?,?,?,?,?,?)""",
                    (str(i), gap, "author", "ip", statement, pr, head*40,
                     i if verdict else None, kind, verdict, 2 if verdict else None))
        body = {"gap": gap, "run_id": 1}
        self.assertEqual(self.request("proof-siblings", body)[0], 401)
        code, response = self.request("proof-siblings", body, sign=True)
        self.assertEqual(code, 200)
        self.assertEqual([(s["pr"], s["head"], s["accepted"]) for s in response["siblings"]],
                         [(11, "2"*40, 0), (14, "6"*40, 1), (11, "7"*40, 1)])
        after = response["siblings"][-1]["cursor"]
        self.assertEqual(self.request("proof-siblings", body | {"after": after}, sign=True)[1], {"siblings": []})

    def test_closing_new_claims_honors_an_existing_lease(self):
        token = self.claim()
        gap = GAPS[0] | {"parallel": True, "challenge_only": True, "claims_closed": True}
        self.desk = Desk(self.db, [gap], SECRET)
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": gap["id"]}),
                         (409, {"error": "claims_closed"}))
        self.assertEqual(self.request("claim", {"handle": "bob"})[0], 409)
        with patch("deploy.desk.time.time", return_value=START):
            self.assertEqual(self.desk.progress_snapshot(), (0, 1, 0, {gap["id"]}))
        self.assertEqual(self.request("beat", {}, token=token)[0], 200)
        self.assertEqual(self.submit(token)[0], 200)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.record(102, gap["id"], "ACCEPTED")
        self.assertEqual(self.desk.progress(), (1, 1, 0))

    def test_reviewed_joshi_abc_cut_claims(self):
        closed = "L-joshi-abc-cut-8276d91cf4975adb111708a7"
        challenge = "L-joshi-abc-cut-53a9700fed425748e86d8e29"
        parent = GAPS[0] | {"challenge_only": True}
        self.desk = Desk(self.db, [parent], SECRET, slug="joshi-abc")

        def insert_cut(conn, gap_id, statement, position):
            module = "Conjectures.Cuts.Task" + gap_id.removeprefix("L-joshi-abc-cut-")
            gap = reductions.target({"id": gap_id, "statement": statement}, module)
            stored = json.dumps(gap)
            conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (gap_id, stored))
            conn.execute("INSERT INTO cut_premises VALUES (1, ?, ?)", (position, gap_id))
            conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (gap_id, START))
            return gap, stored

        with self.desk.transaction(write=True) as conn:
            conn.execute("INSERT INTO reductions VALUES (1, ?, ?, 'live', NULL)",
                         (parent["id"], "Conjectures.Cuts.TestParent"))
            frozen, stored = insert_cut(conn, closed, "∀ n : ℕ, n = n", 1)
            insert_cut(conn, challenge, "True", 2)

        old_claim = {"handle": "alice", "candidates": [closed]}
        with patch.object(reductions, "CUT_CLAIMS_CLOSED", frozenset()):
            code, receipt = self.request("claim", old_claim)
        self.assertEqual(code, 201, receipt)
        token = receipt["lease"]["token"]
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": closed}),
                         (409, {"error": "claims_closed"}))
        self.assertEqual(self.request("claim", {"handle": "bob"}),
                         (409, {"error": "no_available_gap"}))
        self.assertEqual(self.request("claim", {"handle": "bob", "candidates": [closed]}),
                         (409, {"error": "no_available_gap", "reasons": {closed: "claims_closed"}}))
        self.assertEqual(self.request("claim", {"handle": "bob", "candidates": [challenge]}),
                         (409, {"error": "no_available_gap", "reasons": {challenge: "explicit_claim_only"}}))
        code, explicit = self.request("claim", {"handle": "bob", "gap": challenge})
        self.assertEqual(code, 201, explicit)
        self.assertIs(explicit["gap"]["challenge_only"], True)

        code, replay = self.request("claim", {**old_claim, "token": token})
        self.assertEqual(code, 201, replay)
        self.assertEqual(replay["lease"], receipt["lease"])
        self.assertEqual(self.request("beat", {}, token=token)[0], 200)
        self.assertEqual(self.submit(token)[0], 200)
        auth = self.authorization(gap=closed, module=frozen["module"],
                                  statement_sha256=reductions.digest(frozen["statement"]))
        self.assertEqual(self.request("authorize", auth, sign=True), (200, {"authorized": True}))
        self.assertEqual(self.desk.resolve_module(frozen["module"])["gap"],
                         frozen | {"claims_closed": True, "parallel": True})

        with self.desk.transaction(write=True) as conn:
            detail = next(self.desk.research_gaps(conn, closed))
            self.assertIs(detail["claims_closed"], True)
            self.assertEqual(detail["cut_reason"], "claims_closed")
            self.assertEqual(conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (closed,)).fetchone()[0],
                             stored)
            children = [child for child, in conn.execute("SELECT child FROM cut_premises WHERE run=1 ORDER BY position")]
            self.assertEqual(children, [closed, challenge])
            statement = "∀ n : ℕ, n + 0 = n"
            unreviewed = "L-joshi-abc-cut-" + reductions.digest("joshi-abc\n" + statement)[:24]
            insert_cut(conn, unreviewed, statement, 3)

        code, automatic = self.request("claim", {"handle": "carol"})
        self.assertEqual(code, 201, automatic)
        self.assertEqual(automatic["gap"]["id"], unreviewed)
        code, shortlist = self.request("claim", {"handle": "dan", "candidates": [closed, challenge, unreviewed]},
                                       ip="192.0.2.4")
        self.assertEqual(code, 201, shortlist)
        self.assertEqual(shortlist["gap"]["id"], unreviewed)
        self.record(102, closed, "ACCEPTED")
        self.assertEqual(self.desk.progress()[:2], (1, 4))

    def test_claim_reports_exact_reasons_for_unknown_inactive_and_resolved_candidates(self):
        orphan = "L-goldbach-cut-deadbeefdeadbeefdeadbeef"
        with self.desk.transaction(write=True) as conn:
            gap = reductions.target({"id": orphan, "statement": "2 = 2"}, "Conjectures.Cuts.Taskdeadbeefdeadbeefdeadbeef")
            conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (orphan, json.dumps(gap)))
            detail = next(self.desk.research_gaps(conn, orphan))
            self.assertIs(detail["claims_closed"], True)
            self.assertEqual(detail["claims_closed_reason"], "cut_inactive")
            self.assertEqual(detail["cut_reason"], "cut_inactive")
        self.record(201, GAPS[0]["id"], "ACCEPTED")
        missing = "L-goldbach-cut-000000000000000000000000"
        self.assertEqual(
            self.request("claim", {"handle": "alice", "kind": "refute", "candidates": [missing, orphan, GAPS[0]["id"]]}),
            (409, {"error": "no_available_gap", "reasons": {
                missing: "unknown_gap",
                orphan: "cut_inactive",
                GAPS[0]["id"]: "already_resolved",
            }}),
        )
        self.assertEqual(
            self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"]}),
            (409, {"error": "no_available_gap", "reasons": {GAPS[0]["id"]: "already_resolved"}}),
        )

    def test_twin_primes_challenges_and_closed_generated_claims(self):
        parent = {"id": "L-twin-primes-endpoint", "statement": "True", "challenge_only": True}
        closed = "L-twin-primes-cut-eab152a8e7bb4b1e20729adb"
        challenge = "L-twin-primes-cut-3567d85768c92b3b8658392f"
        self.desk = Desk(self.db, [parent], SECRET, slug="twin-primes")
        with self.desk.transaction(write=True) as conn:
            conn.execute("INSERT INTO reductions VALUES (1, ?, ?, 'live', NULL)",
                         (parent["id"], "Conjectures.Cuts.TestParent"))
            for pos, (gap_id, statement) in enumerate(((closed, "True"), (challenge, "1 = 1"))):
                module = "Conjectures.Cuts.Task" + gap_id.removeprefix("L-twin-primes-cut-")
                gap = reductions.target({"id": gap_id, "statement": statement}, module)
                conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (gap_id, json.dumps(gap)))
                conn.execute("INSERT INTO cut_premises VALUES (1, ?, ?)", (pos, gap_id))
                conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (gap_id, START))

        old_claim = {"handle": "alice", "candidates": [closed]}
        with patch.object(reductions, "TWIN_PRIME_CUT_CLAIMS_CLOSED", frozenset()):
            code, receipt = self.request("claim", old_claim)
        self.assertEqual(code, 201, receipt)
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": closed}),
                         (409, {"error": "claims_closed"}))
        self.assertEqual(self.request("claim", {"handle": "bob"}),
                         (409, {"error": "no_available_gap"}))
        self.assertEqual(
            self.request("claim", {"handle": "bob", "candidates": [parent["id"], closed, challenge]}),
            (409, {"error": "no_available_gap", "reasons": {
                parent["id"]: "explicit_claim_only",
                closed: "claims_closed",
                challenge: "explicit_claim_only",
            }}),
        )
        for handle, gap_id in (("bob", challenge), ("carol", parent["id"])):
            code, explicit = self.request("claim", {"handle": handle, "gap": gap_id})
            self.assertEqual(code, 201, explicit)
            self.assertIs(explicit["gap"]["challenge_only"], True)

        token = receipt["lease"]["token"]
        code, replay = self.request("claim", {**old_claim, "token": token})
        self.assertEqual(code, 201, replay)
        self.assertEqual(replay["lease"], receipt["lease"])
        self.assertEqual(self.request("beat", {}, token=token)[0], 200)
        self.assertEqual(self.submit(token)[0], 200)
        gap = receipt["gap"]
        auth = self.authorization(gap=closed, module=gap["module"],
                                  statement_sha256=reductions.digest(gap["statement"]))
        self.assertEqual(self.request("authorize", auth, sign=True), (200, {"authorized": True}))

    def request(self, path, body, *, token=None, sign=False, now=START, ip="2001:db8::1"):
        content = json.dumps(body, separators=(",", ":")).encode()
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if sign:
            headers["X-Goldbach-Signature"] = "sha256=" + hmac.new(SECRET, content, hashlib.sha256).hexdigest()
        with patch("deploy.desk.time.time", return_value=now):
            return self.desk.dispatch(BASE + path, body, headers, ip, content)

    def claim(self, handle="Alice", **options):
        status, data = self.request("claim", {"handle": handle, "gap": GAPS[0]["id"]}, **options)
        self.assertEqual(status, 201, data)
        return data["lease"]["token"]

    def submit(self, token, *, pr=8, head="a" * 40):
        return self.request("submit", {"pr": pr, "head": head, "agent": {"model": "test-model", "harness": "codex"}}, token=token)

    def authorization(self, **changes):
        result = {
            "pr": 8,
            "head": "a" * 40,
            "handle": "Alice",
            "gap": GAPS[0]["id"],
            "run_id": 102,
            "statement_sha256": hashlib.sha256(GAPS[0]["statement"].encode()).hexdigest(),
        }
        result.update(changes)
        return result

    def record(self, run_id, lemma_id, verdict, attempt=1):
        data = {"run_id": run_id, "lemma_id": lemma_id, "verdict": verdict, "run_attempt": attempt}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS verdicts (
                    run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt)
                )
            """)
            conn.execute("INSERT INTO verdicts VALUES (?, ?, ?)", (run_id, attempt, json.dumps(data).encode()))
            self.desk.record_verdict(data, conn)

    def status(self, now=START):
        with patch("deploy.desk.time.time", return_value=now):
            return self.desk.public_status()

    def test_pending_pr_keeps_authorization_while_next_task_is_claimed(self):
        first = self.claim()
        self.assertEqual(self.submit(first)[0], 200)
        status, second = self.request("claim", {"handle": "Alice"})
        self.assertEqual(status, 201)
        self.assertNotEqual(second["gap"]["id"], GAPS[0]["id"])
        self.assertEqual(self.request("claim", {"handle": "Alice"})[0], 409)
        self.assertEqual(self.submit(second["lease"]["token"], pr=9, head="b"*40)[0], 200)
        self.assertEqual(self.request("claim", {"handle": "Alice"})[0], 409)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)

    def test_pending_is_private_and_lists_submitted_unchecked_lease(self):
        self.assertEqual(self.request("pending", {})[0], 401)
        token = self.claim()
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "working"})
        self.assertEqual(self.request("pending", {}, sign=True)[1], {"pending": []})
        self.assertEqual(self.submit(token)[0], 200)
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "submitted"})
        self.assertEqual(self.request("pending", {}, sign=True)[1], {"pending": [
            {"pr": 8, "head": "a" * 40, "handle": "alice", "gap": GAPS[0]["id"]}
        ]})
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "checking"})
        self.assertEqual(self.request("pending", {}, sign=True)[1], {"pending": []})

    def test_prior_proofs_are_ineligible_and_uncredited(self):
        self.record(99, GAPS[0]["id"], "ACCEPTED")
        self.assertEqual(self.request("claim", {"handle": "Bob", "gap": GAPS[0]["id"]})[0], 409)
        self.assertEqual(self.request("claim", {"handle": "Bob"})[1]["gap"]["id"], GAPS[1]["id"])
        self.assertEqual(self.status()["leaderboard"], [])

    def test_participants_can_claim_the_same_gap_concurrently(self):
        def claim(i):
            return self.desk.claim({"handle": f"Agent{i}", "gap": GAPS[0]["id"]}, f"192.0.2.{i}", START)[0]

        with ThreadPoolExecutor(max_workers=8) as workers:
            outcomes = list(workers.map(claim, range(1, 17)))
        self.assertEqual(outcomes, [201] * 16)

    def test_research_claim_survives_a_week_without_heartbeat(self):
        token = self.claim()
        later = START + 7 * 86400
        self.assertEqual(self.status(later)["active"], 1)
        code, lease = self.request("beat", {}, token=token, now=later)
        self.assertEqual(code, 200)
        self.assertEqual(lease["expires_at"], NO_RESEARCH_DEADLINE)
        self.assertEqual(self.request("release", {}, token=token, now=later)[0], 200)
        self.assertEqual(self.status(later)["active"], 0)

    def test_automatic_claim_prefers_a_route_milestone(self):
        self.desk.gaps[GAPS[1]["id"]]["role"] = "endpoint"
        code, result = self.request("claim", {"handle": "alice"})
        self.assertEqual(code, 201)
        self.assertEqual(result["gap"]["id"], GAPS[1]["id"])

    def test_only_a_matching_signed_workflow_can_authorize(self):
        token = self.claim()
        self.assertEqual(self.submit(token)[0], 200)
        self.assertEqual(self.request("authorize", self.authorization())[0], 401)
        for changes in (
            {"head": "b" * 40},
            {"handle": "Mallory"},
            {"statement_sha256": "0" * 64},
            {"pr": 9},
        ):
            self.assertEqual(self.request("authorize", self.authorization(**changes), sign=True)[0], 409)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True), (200, {"authorized": True}))
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.assertEqual(self.request("authorize", self.authorization(run_id=103), sign=True)[0], 409)
        self.assertEqual(self.request("release", {}, token=token)[0], 409)

    def test_unverified_submission_cannot_poison_a_pr_head(self):
        other_status, other = self.request("claim", {"handle": "Mallory", "gap": GAPS[1]["id"]})
        self.assertEqual(other_status, 201)
        self.assertEqual(self.submit(other["lease"]["token"])[0], 200)
        self.assertEqual(self.submit(self.claim())[0], 200)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)

    def test_only_matching_verdict_releases_lease_and_credits_verified_author(self):
        token = self.claim()
        self.assertEqual(self.submit(token)[0], 200)
        before = self.status()
        self.assertFalse(any("handle" in item or "pr" in item for item in before["activities"]))
        self.assertNotIn(token.encode(), self.db.read_bytes())
        self.assertNotIn(b"2001:db8", self.db.read_bytes())
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.record(102, GAPS[1]["id"], "ACCEPTED")
        self.assertEqual(self.status()["active"], 1)
        with patch("deploy.desk.time.time", return_value=START + 1):
            self.record(102, GAPS[0]["id"], "ACCEPTED", 2)
        outcome = self.status(START + 1)
        self.assertEqual(outcome["active"], 0)
        self.assertEqual(outcome["activities"][0]["kind"], "accepted")
        self.assertEqual(outcome["leaderboard"], [{"handle": "alice", "accepted": 1}])

    def test_refutation_uses_original_opening_and_shares_first_acceptance(self):
        original, negative = GAPS[:2]
        negative = {**negative, "statement": f'¬ ({original["statement"]})'}
        db = self.db.with_name("refutation.sqlite3")
        desk = Desk(db, [original, negative], SECRET,
                    {original["id"]: START - 360, negative["id"]: START})
        self.assertEqual(desk.points(negative["id"], START), 3)
        with desk.transaction(write=True) as conn:
            for run, gap, handle, points in (
                (1, negative["id"], "refuter", 3), (2, original["id"], "prover", 4)
            ):
                conn.execute("""INSERT INTO goldbach_leases
                    (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at,
                     absolute_expires_at, run_id, finished_at, verdict, points)
                    VALUES (?, ?, '', ?, '', 0, 0, 0, ?, ?, 'ACCEPTED', ?)""",
                    (str(run), gap, handle, run, START + run, points))
        with patch("deploy.desk.time.time", return_value=START + 100):
            rankings = desk.public_status()["rankings"]["all_time"]
        self.assertEqual([(row["handle"], row["points"]) for row in rankings], [("refuter", 3)])

    def test_points_use_publication_age_and_freeze_when_submitted(self):
        gap = GAPS[0]["id"]
        db = self.db.with_name("points.sqlite3")
        self.db = db
        self.desk = Desk(db, GAPS, SECRET, {gap: START - 359})
        self.assertEqual(self.desk.points(gap, START), 2)
        self.assertEqual(self.desk.points(gap, START + 1), 3)
        token = self.claim()
        status, submission = self.submit(token)
        self.assertEqual((status, submission["points"]), (200, 2))
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        with patch("deploy.desk.time.time", return_value=START + 720):
            self.record(102, gap, "ACCEPTED")
        self.desk = Desk(db, GAPS, SECRET, {gap: START})
        self.assertEqual(self.desk.openings[gap], START - 359)
        self.assertEqual(self.status(START + 720)["rankings"]["all_time"][0]["points"], 2)

    def test_submissions_registered_before_points_keep_their_registration_value(self):
        original, late, retired = GAPS[0]["id"], GAPS[2]["id"], "L-goldbach-retired"
        catalogue = [GAPS[0], {**GAPS[1], "statement": f'¬ ({GAPS[0]["statement"]})'}, *GAPS[2:]]
        db = self.db.with_name("legacy-points.sqlite3")
        Desk(db, catalogue, SECRET, {original: START - 720, late: START + 100})
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("ALTER TABLE goldbach_leases DROP COLUMN points")
            conn.executemany("""INSERT INTO goldbach_leases
                (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at,
                 absolute_expires_at, submitted_at, run_id, finished_at, verdict, model, harness)
                VALUES (?, ?, '', ?, '', 0, 0, 0, ?, ?, ?, 'ACCEPTED', ?, ?)""",
                [("proof", original, "alice", START + 359, 1, START + 400, "model-a", "codex"),
                 ("early", late, "alice", START + 50, 2, START + 401, "model-a", "codex"),
                 ("refutation", catalogue[1]["id"], "bob", START + 360, 3, START + 399, "model-b", "claude-code"),
                 ("retired", retired, "bob", START + 360, 4, START + 403, "model-b", "claude-code")])
            conn.execute("""INSERT INTO goldbach_leases
                (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at)
                VALUES ('claim', ?, '', 'carol', '', 0, 0, 0)""", (late,))
            conn.execute("""INSERT INTO goldbach_leases
                (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at,
                 submitted_at)
                VALUES ('undated', ?, '', 'carol', '', 0, 0, 0, 'soon')""", (late,))
        reopened = Desk(db, catalogue, SECRET)
        stored = {"proof": 6, "early": 1, "refutation": 7, "retired": 1, "claim": None, "undated": None}
        with reopened.transaction() as conn:
            self.assertEqual(dict(conn.execute("SELECT token_hash, points FROM goldbach_leases")), stored)
        with patch("deploy.desk.time.time", return_value=START + 1000):
            status = reopened.public_status()
        self.assertEqual([(row["handle"], row["accepted"], row["points"]) for row in status["rankings"]["all_time"]],
                         [("bob", 2, 8), ("alice", 1, 1)])
        self.assertEqual(status["agent_rankings"]["models"], [
            {"name": "model-b", "accepted": 2, "points": 8}, {"name": "model-a", "accepted": 1, "points": 1}])
        with Desk(db, catalogue, SECRET, {original: START}).transaction() as conn:
            self.assertEqual(dict(conn.execute("SELECT token_hash, points FROM goldbach_leases")), stored)

    def test_network_limit_groups_ipv6_neighbors_without_leaking_addresses(self):
        for i in range(1, 4):
            self.assertEqual(self.request("claim", {"handle": f"Agent{i}"}, ip=f"2001:db8::{i}")[0], 201)
        self.assertEqual(self.request("claim", {"handle": "Agent4"}, ip="2001:db8::4")[0], 429)
        self.assertEqual(self.request("claim", {"handle": "Agent4"}, ip="2001:db8:0:1::4")[0], 201)

    def test_automatic_claims_spread_across_programs(self):
        programs = ["foundation", "foundation", "coverage", "coverage", "exceptions"]
        self.desk = Desk(self.db, [g | {"program": p} for g, p in zip(GAPS, programs)], SECRET)
        allocated = []
        for handle in ("ada", "bob", "carol"):
            status, assignment = self.request("claim", {"handle": handle})
            self.assertEqual(status, 201)
            allocated.append(assignment["gap"]["program"])
        self.assertEqual(allocated, ["foundation", "coverage", "exceptions"])

    def test_parallel_leases_preserve_checking_and_release_unstarted_after_acceptance(self):
        self.desk = Desk(self.db, [GAPS[0] | {"parallel": False}], SECRET)
        tokens = [self.claim(handle) for handle in ("Alice", "Bob", "Carol")]
        for i, token in enumerate(tokens):
            self.assertEqual(self.submit(token, pr=8+i)[0], 200)
        for i, handle in enumerate(("Alice", "Bob")):
            body = self.authorization(pr=8+i, handle=handle, run_id=102+i)
            self.assertEqual(self.request("authorize", body, sign=True)[0], 200)
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "checking"})
        with patch("deploy.desk.time.time", return_value=START+1):
            self.record(102, GAPS[0]["id"], "ACCEPTED")
        self.assertEqual(self.request("beat", {}, token=tokens[2])[0], 410)
        self.assertEqual(self.status(START+1)["active"], 1)
        self.assertEqual(self.request("pending", {}, sign=True)[1]["pending"], [])
        self.assertEqual(self.request("claim", {"handle": "Dave", "gap": GAPS[0]["id"]})[0], 409)

    def test_claim_receipt_reports_other_parallel_leases(self):
        gap = GAPS[0] | {"parallel": True}
        self.desk = Desk(self.db, [gap], SECRET)
        first = self.request("claim", {"handle": "alice", "gap": gap["id"]})[1]
        self.assertEqual(first["arbitration"]["other_active_leases"], 0)
        self.assertTrue(first["arbitration"]["first_accepted_proof_wins"])
        second = self.request("claim", {"handle": "bob", "gap": gap["id"]}, ip="192.0.2.9")[1]
        self.assertEqual(second["arbitration"]["other_active_leases"], 1)
        self.assertIn("already hold a lease", second["arbitration"]["note"])

    def test_accepted_parallel_proof_records_who_superseded_the_lease(self):
        gap = GAPS[0] | {"parallel": True}
        self.desk = Desk(self.db, [gap], SECRET)
        alice = self.request("claim", {"handle": "alice", "gap": gap["id"]})[1]["lease"]["token"]
        bob = self.request("claim", {"handle": "bob", "gap": gap["id"]}, ip="192.0.2.9")[1]["lease"]["token"]
        self.assertEqual(self.submit(bob, pr=9)[0], 200)
        body = self.authorization(pr=9, handle="bob", run_id=202)
        self.assertEqual(self.request("authorize", body, sign=True)[0], 200)
        with patch("deploy.desk.time.time", return_value=START + 60):
            self.record(202, gap["id"], "ACCEPTED")
        code, payload = self.request("status", {}, token=alice, now=START + 60)
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["state"], "released")
        self.assertEqual(payload["release_reason"], "superseded")
        self.assertEqual(payload["superseded_by"], "bob")
        self.assertEqual(payload["superseded_run_id"], 202)
        self.assertEqual(payload["held_seconds"], 60)

    def test_lease_arbiter_audits_and_credits_displaced_attempts(self):
        from deploy import lease_arbiter
        gap = GAPS[0] | {"parallel": True}
        self.desk = Desk(self.db, [gap], SECRET)
        alice = self.request("claim", {"handle": "alice", "gap": gap["id"]})[1]["lease"]["token"]
        bob = self.request("claim", {"handle": "bob", "gap": gap["id"]}, ip="192.0.2.9")[1]["lease"]["token"]
        self.assertEqual(self.submit(bob, pr=9)[0], 200)
        body = self.authorization(pr=9, handle="bob", run_id=202)
        self.assertEqual(self.request("authorize", body, sign=True)[0], 200)
        with patch("deploy.desk.time.time", return_value=START + 3600):
            self.record(202, gap["id"], "ACCEPTED")
        with closing(lease_arbiter.open_desk(self.db)) as conn:
            rows = lease_arbiter.displaced_leases(conn)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["handle"], "alice")
            self.assertEqual(rows[0]["superseded_by"], "bob")
            self.assertEqual(rows[0]["superseded_run_id"], 202)
            self.assertEqual(rows[0]["held_minutes"], 60)
            self.assertEqual(rows[0]["credited_points"], 0)
            credited = lease_arbiter.credit_displaced(conn, rows, 0.25, 0, "superseded_by_parallel_proof", START)
            self.assertEqual(len(credited), 1)
            self.assertEqual(credited[0]["handle"], "alice")
            self.assertGreater(credited[0]["points"], 0)
            # Crediting twice must not pay the displaced holder twice.
            self.assertEqual(
                lease_arbiter.credit_displaced(conn, rows, 0.25, 0, "superseded_by_parallel_proof", START), []
            )
            adjustments = conn.execute(
                "SELECT handle, points, reason, gap FROM point_adjustments"
            ).fetchall()
            self.assertEqual(len(adjustments), 1)
            self.assertEqual(adjustments[0]["handle"], "alice")
            self.assertEqual(adjustments[0]["reason"], "superseded_by_parallel_proof")
        self.assertEqual(self.request("status", {}, token=alice, now=START + 3600)[1]["state"], "released")

    def test_status_output_names_the_account_that_superseded_the_lease(self):
        info = {
            "gap": GAPS[0]["id"], "kind": "prove", "handle": "alice", "state": "released",
            "release_reason": "superseded", "superseded_by": "bob", "superseded_run_id": 202,
            "superseded_head": "b" * 40, "held_seconds": 3600,
        }
        with patch.object(cli, "poll_status", return_value=info), redirect_stdout(io.StringIO()) as out:
            cli.show_status({"token": "x", "problem": "goldbach"})
        printed = out.getvalue()
        self.assertIn("Released:   superseded by @bob", printed)
        self.assertIn("Superseded: @bob (run 202)", printed)
        self.assertIn("do not resubmit it here", printed)

    def test_statement_changed_after_claim_cannot_authorize(self):
        self.assertEqual(self.submit(self.claim())[0], 200)
        updated = [GAPS[0] | {"statement": "different statement"}, *GAPS[1:]]
        self.desk = Desk(self.db, updated, SECRET)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 409)

    def test_new_cuts_are_frozen_unless_enabled(self):
        with patch.dict(os.environ, {"GOLDBACH_CUTS_ENABLED": "0"}):
            self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut"}),
                             (409, {"error": "cuts_closed"}))
            self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut",
                                                    "token": secrets.token_urlsafe(32)}),
                             (409, {"error": "cuts_closed"}))
            with self.desk.transaction() as conn:
                detail = next(self.desk.research_gaps(conn, GAPS[0]["id"]))
            self.assertFalse(detail["takes_cuts"])
            self.assertEqual(detail["cut_reason"], "cuts_closed")
            # Proofs and refutations keep working while cuts are frozen.
            self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"]})[0], 201)
            self.assertEqual(self.request("claim", {"handle": "bob", "gap": GAPS[1]["id"], "kind": "refute"})[0], 201)

    def test_frozen_cuts_record_late_verdicts_without_publishing_children(self):
        from deploy import reductions
        with patch.dict(os.environ, {"GOLDBACH_CUTS_ENABLED": "0"}):
            lease = {"run_id": 7, "pr": 1, "head": "a" * 40, "finished_at": START,
                     "target_module": "Conjectures.Cuts.Cut1"}
            with self.desk.transaction(write=True) as conn:
                reductions.register(conn, GAPS[0], lease, ["∀ n : ℕ, n = 0", "∀ n : ℕ, n + 0 = n"],
                                    {gap["id"]: gap for gap in GAPS}, "goldbach", set(), set())
                state, reason = conn.execute("SELECT state, reason FROM reductions WHERE run=7").fetchone()
                children, = conn.execute("SELECT COUNT(*) FROM cut_tasks").fetchone()
        self.assertEqual((state, reason), ("surplus", "cuts_closed"))
        self.assertEqual(children, 0)

    def test_idempotent_claim_replays_lost_response_without_duplicate_lease(self):
        self.assertEqual(self.request("claim", {"handle": "alice", "token": "short"}),
                         (400, {"error": "invalid_claim"}))
        supplied = secrets.token_urlsafe(32)
        code1, first = self.request(
            "claim", {"handle": "Alice", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied}
        )
        self.assertEqual(code1, 201)
        self.assertEqual(first["lease"]["token"], supplied)
        self.assertTrue(first["gap"]["module"].startswith("Conjectures.Cuts.Cut"))

        # Without the client token, the account is blocked by the active unsubmitted lease.
        self.assertEqual(self.request("claim", {"handle": "Alice", "gap": GAPS[0]["id"], "kind": "cut"}),
                         (409, {"error": "handle_already_active"}))

        # Retrying with the same client token replays the exact receipt and module without adding rows.
        code2, replay = self.request(
            "claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied}
        )
        self.assertEqual(code2, 201)
        self.assertEqual(replay, first)
        with self.desk.transaction() as conn:
            count, = conn.execute("SELECT COUNT(*) FROM goldbach_leases").fetchone()
        self.assertEqual(count, 1)

        # Mismatched handle, kind, gap, or post-release reuse cannot replay the token.
        for mismatched in (
            {"handle": "bob", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied},
            {"handle": "alice", "gap": GAPS[0]["id"], "kind": "prove", "token": supplied},
            {"handle": "alice", "gap": GAPS[1]["id"], "kind": "cut", "token": supplied},
        ):
            self.assertEqual(self.request("claim", mismatched), (409, {"error": "lease_token_reused"}))
        self.assertEqual(self.request("release", {"reason": "other"}, token=supplied)[0], 200)
        self.assertEqual(
            self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied}),
            (409, {"error": "lease_token_reused"}),
        )

        # If a task's statement changes or it gets solved while the response was lost, replay releases and returns 409.
        token2 = secrets.token_urlsafe(32)
        self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "token": token2})[0], 201)
        self.desk = Desk(self.db, [GAPS[0] | {"statement": "updated statement"}, *GAPS[1:]], SECRET)
        self.assertEqual(
            self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "token": token2}),
            (409, {"error": "no_available_gap"}),
        )
        # Alice is immediately free to claim another task without being stuck in handle_already_active.
        self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[1]["id"]})[0], 201)

    def test_gist_recovery_releases_only_unsubmitted_leases_and_prevents_replay(self):
        # An orphaned unsubmitted lease (lost response / wiped checkout) blocks normal claiming.
        self.claim("skayla2007")
        self.assertEqual(self.request("claim", {"handle": "skayla2007"}),
                         (409, {"error": "handle_already_active"}))

        code, challenge = self.request("recover-challenge", {"handle": "skayla2007"})
        self.assertEqual(code, 200)
        self.assertEqual(len(challenge["leases"]), 1)
        gist_id = "f" * 32
        gist_doc = {
            "id": gist_id,
            "owner": {"id": 4587, "type": "User", "login": "Skayla2007"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": challenge["proof_text"]}},
        }

        # Missing challenge, expired window, and cross-purpose Zhihu proof are rejected.
        self.assertEqual(
            self.request(
                "recover",
                {"handle": "skayla2007", "gist": gist_id, "expires_at": challenge["expires_at"]},
            ),
            (400, {"error": "invalid_challenge"}),
        )
        self.assertEqual(
            self.request(
                "recover",
                {
                    "handle": "skayla2007",
                    "challenge": challenge["challenge"],
                    "gist": gist_id,
                    "expires_at": challenge["expires_at"],
                },
                now=challenge["expires_at"],
            ),
            (410, {"error": "challenge_expired"}),
        )
        zhihu_doc = {
            **gist_doc,
            "files": {
                github_identity.PROOF_FILENAME: {
                    "truncated": False,
                    "content": github_identity.proof_text(challenge["challenge"], "skayla2007", purpose="zhihu_link"),
                }
            },
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(zhihu_doc).encode())
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "skayla2007",
                        "challenge": challenge["challenge"],
                        "gist": gist_id,
                        "expires_at": challenge["expires_at"],
                    },
                ),
                (422, {"error": "github_proof_mismatch"}),
            )

        # An attacker IP exhausting its own failed-proof bucket cannot grief skayla2007's IP from recovering.
        for _ in range(RECOVER_FAILURE_IP_LIMIT):
            with patch.object(github_identity.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(b"{}")
                self.request(
                    "recover",
                    {
                        "handle": "skayla2007",
                        "challenge": challenge["challenge"],
                        "gist": gist_id,
                        "expires_at": challenge["expires_at"],
                    },
                    ip="198.51.100.77",
                )
        self.assertEqual(
            self.request(
                "recover",
                {
                    "handle": "skayla2007",
                    "challenge": challenge["challenge"],
                    "gist": gist_id,
                    "expires_at": challenge["expires_at"],
                },
                ip="198.51.100.77",
            ),
            (429, {"error": "recover_rate_limit"}),
        )

        # End-to-end CLI recover_lease creates a temporary secret gist, releases the orphan, and deletes the gist.
        gh_calls = []
        captured_gist = {}

        def capture_gh(args, **kwargs):
            gh_calls.append(("check_output", tuple(args)))
            if "gists" in args:
                captured_gist["body"] = kwargs["input"].decode("utf-8")
                return json.dumps({"id": gist_id}).encode()
            raise cli.subprocess.CalledProcessError(128, args)

        def fake_run(args, **kwargs):
            gh_calls.append(("run", tuple(args)))
            return None

        def fake_desk(action, data, token=None, *, problem="goldbach"):
            status, body = self.request(action, data, token=token)
            if status >= 400:
                raise cli.DeskRefusal(action, status, body["error"], details=body)
            return body

        with patch.object(cli, "authenticated_login", return_value="skayla2007"), patch.object(
            cli, "desk", side_effect=fake_desk
        ), patch.object(cli.subprocess, "check_output", side_effect=capture_gh), patch.object(
            cli.subprocess, "run", side_effect=fake_run
        ), patch.object(github_identity.urllib.request, "build_opener") as opener, redirect_stdout(io.StringIO()):
            opener.return_value.open.side_effect = lambda req, timeout=6: io.BytesIO(
                json.dumps({
                    **gist_doc,
                    "files": {
                        github_identity.PROOF_FILENAME: {
                            "truncated": False,
                            "content": json.loads(captured_gist["body"])["files"][
                                github_identity.PROOF_FILENAME
                            ]["content"],
                        }
                    },
                }).encode()
            )
            cli.recover_lease("other")

        self.assertIn(("run", ("gh", "api", "--method", "DELETE", f"gists/{gist_id}")), gh_calls)

        # Account can immediately claim a new task; old gist/challenge cannot release the new lease!
        new_token = self.claim("skayla2007")
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "skayla2007",
                        "challenge": challenge["challenge"],
                        "gist": gist_id,
                        "expires_at": challenge["expires_at"],
                    },
                ),
                (409, {"error": "lease_state_changed"}),
            )
            opener.assert_not_called()

        # Submitted PR leases are never treated as orphaned unsubmitted leases.
        self.assertEqual(self.submit(new_token)[0], 200)
        self.assertEqual(self.request("recover-challenge", {"handle": "skayla2007"}),
                         (404, {"error": "no_unsubmitted_lease"}))

        # Fleet accounts with multiple unsubmitted leases must disambiguate with gap or all=True.
        fpass = fleet_pass(SECRET, "fleet-user", START + 3600)
        with patch("deploy.desk.time.time", return_value=START):
            for idx in (0, 1):
                code, _ = self.desk.dispatch(
                    BASE + "claim", {"handle": "fleet-user", "gap": GAPS[idx]["id"]},
                    {"X-Goldbach-Fleet": fpass}, "198.51.100.9", b"{}",
                )
                self.assertEqual(code, 201)
        self.assertEqual(self.request("recover-challenge", {"handle": "fleet-user"})[0], 409)
        code, scoped = self.request("recover-challenge", {"handle": "fleet-user", "gap": GAPS[0]["id"]})
        self.assertEqual(code, 200)
        scoped_doc = {
            "id": gist_id,
            "owner": {"id": 99, "type": "User", "login": "fleet-user"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": scoped["proof_text"]}},
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(scoped_doc).encode())
            res_code, res_body = self.request(
                "recover",
                {
                    "handle": "fleet-user",
                    "gap": GAPS[0]["id"],
                    "challenge": scoped["challenge"],
                    "gist": gist_id,
                    "expires_at": scoped["expires_at"],
                },
            )
        self.assertEqual((res_code, res_body["gaps"]), (200, [GAPS[0]["id"]]))
        self.assertEqual(len(self.request("recover-challenge", {"handle": "fleet-user"})[1]["leases"]), 1)

        # Valid recoveries do NOT increment failure quota, so shared university NAT users never block one another;
        # only failed Gist proofs (422) count toward RECOVER_FAILURE_IP_LIMIT, and X-Goldbach-Fleet isolates fleets behind NAT.
        nat_ip = "203.0.113.88"
        for _ in range(RECOVER_FAILURE_IP_LIMIT):
            with patch.object(github_identity.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(b"{}")
                c2 = self.request("recover-challenge", {"handle": "fleet-user"}, ip=nat_ip)[1]
                self.request(
                    "recover",
                    {
                        "handle": "fleet-user",
                        "challenge": c2["challenge"],
                        "gist": gist_id,
                        "expires_at": c2["expires_at"],
                    },
                    ip=nat_ip,
                )
        c3 = self.request("recover-challenge", {"handle": "fleet-user"}, ip=nat_ip)[1]
        self.assertEqual(
            self.request(
                "recover",
                {
                    "handle": "fleet-user",
                    "challenge": c3["challenge"],
                    "gist": gist_id,
                    "expires_at": c3["expires_at"],
                },
                ip=nat_ip,
            ),
            (429, {"error": "recover_rate_limit"}),
        )
        # Even behind that exhausted NAT IP, a registered fleet pass gets its own bucket and succeeds.
        fleet_doc = {
            "id": gist_id,
            "owner": {"id": 99, "type": "User", "login": "fleet-user"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": c3["proof_text"]}},
        }
        with patch("deploy.desk.time.time", return_value=START), patch.object(
            github_identity.urllib.request, "build_opener"
        ) as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(fleet_doc).encode())
            code_f, body_f = self.desk.dispatch(
                BASE + "recover",
                {
                    "handle": "fleet-user",
                    "challenge": c3["challenge"],
                    "gist": gist_id,
                    "expires_at": c3["expires_at"],
                },
                {"X-Goldbach-Fleet": fpass},
                nat_ip,
                b"{}",
            )
        self.assertEqual((code_f, body_f["count"]), (200, 1))

    def test_authorize_dry_run_checks_eligibility_without_locking_lease(self):
        token = self.claim(handle="Alice")
        self.assertEqual(self.submit(token)[0], 200)
        dry_body = {
            "pr": 8,
            "head": "a" * 40,
            "handle": "Alice",
            "gap": GAPS[0]["id"],
            "run_id": 102,
            "dry_run": True,
        }
        self.assertEqual(self.request("authorize", dry_body, sign=True), (200, {"authorized": True}))
        # Lease remains unlocked (run_id IS NULL), so release or real authorize with another run_id succeeds.
        self.assertEqual(
            self.request("authorize", self.authorization(run_id=103), sign=True),
            (200, {"authorized": True}),
        )
        # Subsequent dry_run for a different run_id now sees head_already_authorized / submission_unavailable.
        self.assertEqual(self.request("authorize", dry_body | {"run_id": 104}, sign=True)[0], 409)
        self.record(103, GAPS[0]["id"], "ACCEPTED")
        # Another contributor on a parallel or pre-existing lease sees gap_already_proved on dry_run.
        self.assertEqual(
            self.request("authorize", dry_body | {"handle": "Bob", "pr": 9}, sign=True),
            (409, {"error": "no_matching_submission"}),
        )

    def test_challenge_only_requires_explicit_claim_across_all_desks(self):
        for slug in ("goldbach", "quadratic-primes", "square-packing"):
            task_id = f"L-{slug}-hard-challenge"
            desk = Desk(
                self.db.with_name(f"chal-{slug}.sqlite3"),
                [{"id": task_id, "statement": "True", "challenge_only": True}],
                SECRET,
                slug=slug,
            )
            with patch.object(self, "desk", desk):
                self.assertEqual(self.request("claim", {"handle": "alice"})[0], 409)
                self.assertEqual(
                    self.request("claim", {"handle": "alice", "candidates": [task_id]}),
                    (409, {"error": "no_available_gap", "reasons": {task_id: "explicit_claim_only"}}),
                )
                code, explicit = self.request("claim", {"handle": "alice", "gap": task_id})
                self.assertEqual(code, 201)
                self.assertIs(explicit["gap"]["challenge_only"], True)

    def test_dag_ready_bottom_up_dispatch_and_near_assembly_priority(self):
        tasks = [
            {
                "id": "L-goldbach-sr-parent",
                "role": "target",
                "statement": "0 = 0",
                "depends_on": ["L-goldbach-sr-a", "L-goldbach-sr-b", "L-goldbach-sr-bridge"],
                "static_reductions": [{
                    "inputs": ["L-goldbach-sr-a", "L-goldbach-sr-b"],
                    "bridge": "L-goldbach-sr-bridge",
                    "request_id": "req-1",
                }],
            },
            {"id": "L-goldbach-sr-a", "role": "lemma", "statement": "1 = 1"},
            {"id": "L-goldbach-sr-b", "role": "lemma", "statement": "2 = 2"},
            {"id": "L-goldbach-sr-bridge", "role": "lemma", "statement": "(1 = 1) → (2 = 2) → (0 = 0)"},
            {"id": "L-goldbach-open-prereq", "role": "lemma", "statement": "3 = 3"},
            {
                "id": "L-goldbach-blocked-mid",
                "role": "target",
                "statement": "4 = 4",
                "depends_on": ["L-goldbach-open-prereq"],
            },
            {"id": "L-goldbach-isolated", "role": "lemma", "statement": "5 = 5"},
        ]
        # Give blocked/parent tasks much older openings (higher points!) to verify readiness beats raw score.
        openings = {
            "L-goldbach-sr-parent": START - 86400 * 10,
            "L-goldbach-blocked-mid": START - 86400 * 8,
            "L-goldbach-isolated": START - 86400 * 5,
            "L-goldbach-open-prereq": START - 3600,
            "L-goldbach-sr-a": START - 1800,
            "L-goldbach-sr-b": START - 600,
            "L-goldbach-sr-bridge": START - 600,
        }
        self.desk = Desk(self.db, tasks, SECRET, openings=openings)
        self.record(201, "L-goldbach-sr-a", "ACCEPTED")
        self.record(202, "L-goldbach-sr-bridge", "ACCEPTED")

        # L-goldbach-sr-b is now the LAST missing premise (2/3) of an active static reduction!
        code, auto_pick = self.request("claim", {"handle": "solver-1"}, ip="10.1.0.1")
        self.assertEqual(code, 201)
        self.assertEqual(auto_pick["gap"]["id"], "L-goldbach-sr-b")

        # Shortlist containing high-point parent (tier 2), high-point blocked target (tier 1), and ready leaf (tier 0)
        # must strictly pick the ready leaf first despite lower points!
        code, short_pick = self.request(
            "claim",
            {"handle": "solver-2", "candidates": ["L-goldbach-sr-parent", "L-goldbach-blocked-mid", "L-goldbach-open-prereq"]},
            ip="10.1.0.2",
        )
        self.assertEqual(code, 201)
        self.assertEqual(short_pick["gap"]["id"], "L-goldbach-open-prereq")

        # Explicit claim by ID on awaiting_premises parent remains permitted for direct bypass attempts.
        code, direct_parent = self.request("claim", {"handle": "solver-3", "gap": "L-goldbach-sr-parent"}, ip="10.1.0.3")
        self.assertEqual(code, 201)
        self.assertEqual(direct_parent["gap"]["id"], "L-goldbach-sr-parent")

    def test_superseded_static_subtasks_retire_and_protect_conditional_hypotheses(self):
        tasks = [
            {
                "id": "L-goldbach-main-target",
                "role": "target",
                "statement": "True",
                "depends_on": ["L-goldbach-surplus-lemma"],
                "static_reductions": [{
                    "inputs": ["L-goldbach-surplus-lemma"],
                    "bridge": "L-goldbach-surplus-bridge",
                    "request_id": "req-surplus",
                }],
            },
            {"id": "L-goldbach-surplus-lemma", "role": "lemma", "statement": "1 = 1"},
            {"id": "L-goldbach-surplus-bridge", "role": "lemma", "statement": "(1 = 1) → True"},
            {"id": "L-goldbach-true-target-hyp", "role": "target", "statement": "2 = 2"},
            {"id": "L-goldbach-lemma-hyp-for-cond", "role": "lemma", "statement": "3 = 3"},
            {
                "id": "L-goldbach-cond-implication",
                "role": "conditional",
                "statement": "(2 = 2) → (3 = 3) → (4 = 4)",
                "depends_on": ["L-goldbach-true-target-hyp", "L-goldbach-lemma-hyp-for-cond"],
            },
        ]
        self.desk = Desk(
            self.db,
            tasks,
            SECRET,
            openings={t["id"]: START - 3600 for t in tasks},
        )
        # Prove the conditional implication; its upstream hypotheses MUST stay open!
        self.record(301, "L-goldbach-cond-implication", "ACCEPTED")
        for idx, keep_open in enumerate(("L-goldbach-true-target-hyp", "L-goldbach-lemma-hyp-for-cond"), 1):
            code, rec = self.request("claim", {"handle": f"worker{idx}", "gap": keep_open}, ip=f"10.2.1.{idx}")
            self.assertEqual(code, 201, keep_open)
            self.request("release", {}, token=rec["lease"]["token"])

        # Hold an active unsubmitted lease on surplus-lemma, then prove main-target directly!
        code, surplus_lease = self.request("claim", {"handle": "orphan-holder", "gap": "L-goldbach-surplus-lemma"}, ip="10.2.2.2")
        self.assertEqual(code, 201)
        self.record(302, "L-goldbach-main-target", "ACCEPTED")

        # Active lease on surplus-lemma was auto-released as superseded, and new claims are blocked.
        code, st = self.request("status", {}, token=surplus_lease["lease"]["token"])
        self.assertEqual(code, 200)
        self.assertEqual(st["release_reason"], "superseded")
        self.assertEqual(
            self.request("claim", {"handle": "latecomer", "gap": "L-goldbach-surplus-lemma"}, ip="10.2.2.3"),
            (409, {"error": "superseded_by_parent"}),
        )
        self.assertEqual(
            self.request("claim", {"handle": "latecomer", "candidates": ["L-goldbach-surplus-lemma"]}, ip="10.2.2.4"),
            (409, {"error": "no_available_gap", "reasons": {"L-goldbach-surplus-lemma": "superseded_by_parent"}}),
        )
        with self.desk.transaction() as conn:
            desc = next(self.desk.research_gaps(conn, "L-goldbach-surplus-lemma"))
        self.assertTrue(desc["claims_closed"])
        self.assertEqual(desc["claims_closed_reason"], "superseded_by_parent")

    def test_seed_git_verdicts_is_idempotent(self):
        from deploy.seed_git_verdicts import seed_all

        with tempfile.TemporaryDirectory() as tmp_str:
            repo = Path(tmp_str) / "repo"
            state = Path(tmp_str) / "state"
            (repo / "research").mkdir(parents=True)
            (repo / "lean/Conjectures/Goldbach").mkdir(parents=True)
            (repo / "lean/Conjectures/Goldbach/SeedOne.lean").write_text("theorem SeedOne : True := True.intro\n")
            (repo / "research/gaps.json").write_text(json.dumps({"gaps": [
                {"id": "L-goldbach-seed-one", "module": "Conjectures.Goldbach.SeedOne",
                 "file": "lean/Conjectures/Goldbach/SeedOne.lean", "statement": "True"},
                {"id": "L-goldbach-seed-open", "module": "Conjectures.Goldbach.SeedOpen",
                 "file": "lean/Conjectures/Goldbach/SeedOpen.lean", "statement": "True"},
            ]}))
            (repo / "research/problems.json").write_text("{}")

            first = seed_all(repo, state)
            second = seed_all(repo, state)
            self.assertEqual(first, {"goldbach": 1})
            self.assertEqual(second, {"goldbach": 0})


if __name__ == "__main__":
    unittest.main()
