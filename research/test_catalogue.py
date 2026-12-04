import re
"""Check the public research queue and the scope of its analytic targets."""

import hashlib
import json
import unittest
from pathlib import Path
from urllib.parse import urlparse

from research.build_catalogue import proof_location

GAPS = json.loads(Path(__file__).with_name("gaps.json").read_text(encoding="utf-8"))["gaps"]
PROBLEMS = json.loads(Path(__file__).with_name("problems.json").read_text(encoding="utf-8"))


class CatalogueTests(unittest.TestCase):
    def check_proof_location(self, slug, gap):
        # The registry owns published locations. Some older certificates joined
        # adjacent numeric fields before new task IDs began separating them.
        canonical = proof_location(slug, gap["id"])["module"]
        joined = re.sub(r"(?<=\d)Part(?=\d)", "", canonical)
        self.assertIn(gap["module"], {canonical, joined})
        self.assertEqual(gap["file"], f"lean/{gap['module'].replace('.', '/')}.lean")

    def test_numbered_certificates_keep_distinct_module_names(self):
        assigned = {g["id"]: g["module"] for g in PROBLEMS["log-rank"]["gaps"]}
        for right in range(1, 5):
            ids = (f"L-log-rank-cert-1-1{right}", f"L-log-rank-cert-11-{right}")
            modules = [proof_location("log-rank", ident)["module"] for ident in ids]
            self.assertEqual(modules, [f"Conjectures.LogRank.Cert1Part1{right}",
                                       f"Conjectures.LogRank.Cert11Part{right}"])
            self.assertEqual([assigned[ident] for ident in ids], modules)

    def test_problem_tasks_have_unique_names_and_respect_scope(self):
        all_gaps = GAPS + [gap for problem in PROBLEMS.values() for gap in problem["gaps"]]
        for key in ("id", "file", "module"):
            values = [gap[key] for gap in all_gaps]
            self.assertEqual(len(values), len(set(values)), key)
        for slug, problem in PROBLEMS.items():
            self.assertRegex(slug, r"^[a-z]+(?:-[a-z]+)*$")
            self.assertTrue(any(gap.get("parallel") is True for gap in problem["gaps"]), slug)
            for gap in problem["gaps"]:
                with self.subTest(problem=slug, gap=gap["id"]):
                    self.assertRegex(gap["id"], rf"^L-{slug}-[a-z0-9]+(?:-[a-z0-9]+)*$")
                    self.assertLessEqual(len(gap["id"]), 64)
                    self.check_proof_location(slug, gap)
                    self.assertIn(gap["program"], {"foundation", "correlation"})
                    for lang in ("en", "zh"):
                        self.assertTrue(gap["plain_statement"][lang].strip())

    def test_roadmap_links_resolve_within_their_own_problem(self):
        for slug, problem in PROBLEMS.items():
            ids = {gap["id"] for gap in problem["gaps"]}
            routes = [s.get("route_id") or s["route_source"] for s in problem["roadmap"]]
            self.assertEqual(len(routes), len(set(routes)))
            members = [t["id"] for s in problem["roadmap"] for t in s["tasks"]]
            self.assertEqual(len(members), len(set(members)))
            for route in routes:
                self.assertRegex(route, r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
                self.assertNotEqual(route, "unclassified")
            for stage in problem["roadmap"]:
                with self.subTest(problem=slug, stage=stage["en"][0]):
                    self.assertTrue(stage["tasks"])
                    for task in stage["tasks"]:
                        self.assertIn(task["id"], ids)
                        for lang in ("zh", "en"):
                            self.assertTrue(task[lang].strip())

    def test_lease_ids_and_pr_paths(self):
        for key in ("id", "file", "module"):
            values = [gap[key] for gap in GAPS]
            self.assertEqual(len(values), len(set(values)), key)
        for gap in GAPS:
            with self.subTest(gap=gap["id"]):
                self.assertRegex(gap["id"], r"^L-goldbach-[a-z0-9]+(?:-[a-z0-9]+)*$")
                self.assertLessEqual(len(gap["id"]), 64)
                self.check_proof_location("goldbach", gap)
                for lang in ("en", "zh"):
                    self.assertTrue(gap["plain_statement"][lang].strip())

    def test_goldbach_tracks_separate_sublemmas_from_the_endpoint(self):
        tracks = json.loads(Path(__file__).with_name("gaps.json").read_bytes())["tracks"]
        keys = {t["id"] for t in tracks}
        tasks = [g for g in GAPS if "track" in g]
        self.assertGreaterEqual(len(tasks), 100)
        self.assertEqual(len({g["statement"] for g in tasks}), len(tasks))
        self.assertEqual({g["track"] for g in tasks}, keys)
        for track in tracks:
            self.assertTrue(set(track["feeds"]) <= keys)
        self.assertTrue(all(g["role"] in {"lemma", "conditional", "target"} for g in tasks))
        self.assertEqual([g["id"] for g in GAPS if g.get("role") == "endpoint"],
                         ["L-goldbach-binary-pointwise-positivity"])

    def test_audited_claim_policy_and_fourth_moment_refutation(self):
        gaps = {g["id"].removeprefix("L-goldbach-"): g for g in GAPS}
        closed = ("binary-pointwise-positivity", "dyadic-correlation-floor", "arc-minor-saving",
                  "bulk-signed-floor", "frontier-spatial-diag-series-margin")
        explicit = (
            "frontier-antispike-shift-transfer", "frontier-no-siegel-zero", "frontier-bv-three-fifths-level",
            "dyadic-central-prime-mass", "frontier-deep-three-quarters-saving", "frontier-skirt-medium-moduli",
            "frontier-sqrt-modulus-arc-band", "finite-fixed-progression-unit-error",
            "frontier-grh-medium-zones", "frontier-skirt-polylog-moduli", "deep-fourth-moment-refutation",
            *("frontier-type2-" + cell for cell in
              ("b1-b1", "b1-b2", "b1-b3", "b2-b2", "b2-b3", "b3-b3-parity", "b1-b4", "b2-b4", "b3-b4")),
        )
        for key in (*closed, *explicit):
            with self.subTest(gap=key):
                self.assertIs(gaps[key].get("challenge_only"), True)
                self.assertEqual(gaps[key].get("claims_closed", False), key in closed)
        retired = gaps["frontier-deep-fourth-moment-conjecture"]
        self.assertIs(retired.get("challenge_only"), True)
        self.assertIs(retired.get("claims_closed"), True)
        self.assertEqual(retired["refutation"]["pr"], 2508)
        negation = gaps["deep-fourth-moment-refutation"]["statement"]
        self.assertTrue(negation.startswith("¬ (") and negation.endswith(")"))
        self.assertEqual(negation[3:-1], retired["statement"])
        frozen = hashlib.sha256(retired["statement"].encode("utf-8")).hexdigest()
        self.assertEqual(frozen, "41dcb3eeed67239ec1493cf89db1dffea1df1fc0bd2453ca4bb75a641add1476")

    def test_new_route_labels_and_dependencies(self):
        from graphlib import TopologicalSorter

        all_gaps = GAPS + [gap for problem in PROBLEMS.values() for gap in problem["gaps"]]
        by_id = {g["id"]: g for g in all_gaps}
        graph = TopologicalSorter()
        seen = set()
        for track, prefix in (("theta-reflection", "TH"), ("odd-character-interference", "OC")):
            cohort = [g for g in GAPS if g.get("track") == track]
            self.assertTrue(cohort)
            for g in cohort:
                title = g["plain_statement"]
                match = re.search(rf" · ({prefix}-[0-9]{{4}}) · ", title["zh"])
                self.assertTrue(match, g["id"])
                serial = match.group(1)
                self.assertNotIn(serial, seen)
                seen.add(serial)
                self.assertTrue(title["zh"].startswith("新路线 · "))
                self.assertIn(serial, title["en"])
                for dep in g["depends_on"]:
                    self.assertIn(dep, by_id)
                graph.add(g["id"], *g["depends_on"])
        list(graph.static_order())

    def test_global_cross_desk_dag_and_static_reductions(self):
        from graphlib import TopologicalSorter

        all_gaps = GAPS + [gap for problem in PROBLEMS.values() for gap in problem["gaps"]]
        by_id = {g["id"]: g for g in all_gaps}
        graph = TopologicalSorter()
        reduction_count = 0
        for g in all_gaps:
            deps = g.get("depends_on", [])
            for dep in deps:
                self.assertIn(dep, by_id, g["id"])
            graph.add(g["id"], *deps)
            for red in g.get("static_reductions", []):
                reduction_count += 1
                self.assertTrue(red["inputs"])
                self.assertIn(red["bridge"], by_id)
                for inp in red["inputs"]:
                    self.assertIn(inp, by_id)
                    self.assertIn(inp, deps)
                self.assertIn(red["bridge"], deps)
        list(graph.static_order())
        self.assertGreaterEqual(reduction_count, 20)
        # Verify real proof imports and change-sets were reconciled into depends_on.
        self.assertTrue(by_id["L-goldbach-linnik-ten-all-even-grh"]["depends_on"])
        self.assertIn("L-twin-primes-unconditional-short", by_id["L-goldbach-bv-endpoint-split"]["depends_on"])

    def test_mellin_windows_allow_nonzero_compactly_supported_functions(self):
        # At the pinned Mathlib revision the top ContDiff order denotes analyticity.
        mellin = {g["id"]: g["statement"] for g in GAPS
                  if g["id"].startswith("L-goldbach-mellin-")}
        witness = mellin["L-goldbach-mellin-admissible-witness"]
        self.assertIn("∃ φ : ℝ → ℝ, Adm φ", witness)
        self.assertIn("φ u=1", witness)
        for statement in mellin.values():
            self.assertNotRegex(statement, r"ContDiff\s+ℝ\s+⊤")

    def test_analytic_programs_and_context(self):
        self.assertEqual({g["program"] for g in GAPS},
                         {"foundation", "grh", "correlation", "exceptions"})
        for gap in GAPS:
            with self.subTest(gap=gap["id"]):
                self.assertNotIn("shard", gap)
                self.assertNotIn("coverage-", gap["id"])
                self.assertTrue(gap["brief"]["zh"].strip())
                self.assertTrue(gap["brief"]["en"].strip())
                source = urlparse(gap["source"])
                self.assertEqual(source.scheme, "https")
                self.assertTrue(source.netloc)
                self.assertIsInstance(gap.get("parallel", False), bool)

    def test_conditional_analytic_claims_preserve_their_inputs(self):
        by_id = {g["id"]: g["statement"] for g in GAPS}
        for suffix in ("rh-zeta-zero-sum", "rh-short-interval-large"):
            self.assertTrue(by_id[f"L-goldbach-{suffix}"].startswith("RiemannHypothesis →"))
        for suffix in ("grh-progression-error", "grh-goldbach-exception-density"):
            claim = by_id[f"L-goldbach-{suffix}"]
            self.assertTrue(claim.startswith("(∀ (Q : ℕ) [NeZero Q]"))
            self.assertIn("DirichletCharacter.LFunction χ s = 0 → s.re = 1 / 2) →", claim)

    def test_final_target_has_all_even_inputs_and_only_prime_weights(self):
        target = next(g for g in GAPS if g["id"] == "L-goldbach-binary-pointwise-positivity")
        self.assertTrue(target["parallel"])
        self.assertEqual(
            target["statement"],
            "∀ n : ℕ, 4 ≤ n → Even n → let w : ℕ → ℝ := fun k => "
            "if Nat.Prime k then Real.log (k : ℝ) else 0; "
            "0 < Finset.sum (Finset.range (n + 1)) (fun p => w p * w (n - p))",
        )

    def test_frontier_script_supports_cross_desk_inputs_and_plans(self):
        import hashlib
        import importlib.util
        from pathlib import Path

        script_path = Path(__file__).resolve().parents[1] / ".agents/skills/goldbach-research-tasks/scripts/frontier.py"
        spec = importlib.util.spec_from_file_location("frontier_script", script_path)
        frontier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(frontier)

        local_parent = {
            "id": "L-twin-primes-demo-parent",
            "statement": "∀ n : ℕ, n = n",
            "plain_statement": {"zh": "父命题", "en": "Parent"},
            "track": "demo",
            "role": "milestone",
            "depends_on": [],
        }
        ext_input = {
            "id": "L-goldbach-demo-lemma",
            "statement": "1 + 1 = 2",
            "plain_statement": {"zh": "跨台引理", "en": "Cross-desk lemma"},
            "track": "core",
            "role": "lemma",
            "depends_on": [],
        }
        parent_sha = hashlib.sha256(local_parent["statement"].encode("utf-8")).hexdigest()
        snapshot = {
            "gaps": [{"id": local_parent["id"], "proved": False, "statement_sha256": parent_sha}],
            "desk": {"assignments": {}},
        }
        ext_sha = hashlib.sha256(ext_input["statement"].encode("utf-8")).hexdigest()
        ext_status = {
            "goldbach": {
                "gaps": [{"id": ext_input["id"], "proved": True, "statement_sha256": ext_sha}],
                "desk": {"assignments": {}},
            }
        }
        prep = frontier.prepare(
            [local_parent], snapshot, parent=local_parent["id"], inputs=[ext_input["id"]],
            external_desks={"goldbach": [ext_input]}, external_status=ext_status,
        )
        self.assertEqual(prep["inputs"][0]["problem"], "goldbach")
        self.assertTrue(prep["inputs"][0]["proved"])
        self.assertEqual(
            prep["proposed_bridge_type"],
            f"({ext_input['statement']}) → ({local_parent['statement']})",
        )

        # Cross-desk cycle through external dependency must be rejected
        cyclic_ext = {**ext_input, "depends_on": [local_parent["id"]]}
        with self.assertRaisesRegex(ValueError, "depends on the proposed parent"):
            frontier.prepare(
                [local_parent], snapshot, parent=local_parent["id"], inputs=[ext_input["id"]],
                external_desks={"goldbach": [cyclic_ext]},
            )

        bridge_stmt = f"({ext_input['statement']}) → (2 + 2 = 4) → ({local_parent['statement']})"
        plan = {
            "version": 1,
            "problem": "twin-primes",
            "base_revision": "a" * 40,
            "request_id": "cross-desk-plan-check",
            "parent": {"id": local_parent["id"], "statement_sha256": parent_sha},
            "motivation": {"zh": "跨台复用测试", "en": "Cross-desk reuse test"},
            "tasks": [
                {
                    "id": "L-twin-primes-demo-child",
                    "statement": "2 + 2 = 4",
                    "plain_statement": {"zh": "子命题", "en": "Child"},
                    "brief": {"zh": "简述", "en": "Brief"},
                    "source": "https://example.org",
                    "program": "sieve",
                    "parallel": True,
                    "assumptions": [],
                    "depends_on": [ext_input["id"]],
                    "route": "demo",
                },
                {
                    "id": "L-twin-primes-demo-bridge",
                    "statement": bridge_stmt,
                    "plain_statement": {"zh": "桥接", "en": "Bridge"},
                    "brief": {"zh": "简述", "en": "Brief"},
                    "source": "https://example.org",
                    "program": "sieve",
                    "parallel": True,
                    "assumptions": [],
                    "depends_on": [ext_input["id"], "L-twin-primes-demo-child"],
                    "route": "demo",
                },
            ],
            "links": [
                {
                    "kind": "sufficient_reduction",
                    "inputs": [ext_input["id"], "L-twin-primes-demo-child"],
                    "output": local_parent["id"],
                    "bridge": "L-twin-primes-demo-bridge",
                    "explanation": {"zh": "归约说明", "en": "Reduction"},
                }
            ],
        }
        reviewed = frontier.review_plan(
            plan, [local_parent], snapshot, "twin-primes", "a" * 40,
            external_desks={"goldbach": [ext_input]},
        )
        self.assertEqual(reviewed["new_tasks"], 2)
        self.assertTrue(reviewed["bridge_obligations"][0]["matches_literal_type"])


if __name__ == "__main__":
    unittest.main()
