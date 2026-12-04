import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prepare_proof import allow_verified_imports


class VerifiedImportTests(unittest.TestCase):
    def test_select_only_requested_verified_source_and_preserve_task_permissions(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            name = "Conjectures.Goldbach.First"
            path = base / "lean/Conjectures/Goldbach/First.lean"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"accepted bytes")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            (base / "verified-imports.json").write_text(json.dumps({name: digest, "Conjectures.Other.Unused": digest}))
            permissions = base / "imports.json"
            permissions.write_text('["ResearchSupport.Defs"]')
            (base / "proof.lean").write_text("import " + name + "\nimport Conjectures.Other.Pending\n")
            allow_verified_imports(base, base)
            self.assertEqual(set(json.loads(permissions.read_text())), {name, "ResearchSupport.Defs"})
            permissions.write_text("[]")
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "differs"):
                allow_verified_imports(base, base)

    def test_allow_verified_imports_includes_promoted_baseline_manifest(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            mod = "Conjectures.Goldbach.PromotedHub"
            src = base / "lean/Conjectures/Goldbach/PromotedHub.lean"
            src.parent.mkdir(parents=True)
            src.write_bytes(b"-- promoted hub\n")
            digest = hashlib.sha256(src.read_bytes()).hexdigest()
            (base / "research").mkdir()
            (base / "research/promoted-baseline.json").write_text(json.dumps({
                "version": 1,
                "modules": {mod: {"file": "lean/Conjectures/Goldbach/PromotedHub.lean", "sha256": digest}},
            }))
            (base / "imports.json").write_text("[]")
            (base / "proof.lean").write_text(f"import {mod}\n")
            allow_verified_imports(base, base)
            self.assertEqual(json.loads((base / "imports.json").read_text()), [mod])

    def test_seed_preserves_dynamic_cuts_and_assembled_proofs(self):
        import sqlite3
        from merge_proofs import git_blob
        from seed_verified_imports import export_records, seed

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dbs = root / "dbs"
            dbs.mkdir()
            store = root / "store"
            base = store / "base"
            (base / "research").mkdir(parents=True)
            static_mod = "Conjectures.Goldbach.Parent"
            static_file = "lean/Conjectures/Goldbach/Parent.lean"
            cut_mod = "Conjectures.Cuts.Task" + "a" * 24
            cut_file = f"lean/Conjectures/Cuts/Task{'a' * 24}.lean"
            (base / "research/gaps.json").write_text(json.dumps({
                "gaps": [{"id": "L-goldbach-parent", "module": static_mod, "file": static_file}],
            }))
            (base / "research/problems.json").write_text("{}")

            static_bytes = b"-- assembled parent\n"
            cut_bytes = b"-- dynamic cut child\n"
            for rel, content in ((static_file, static_bytes), (cut_file, cut_bytes)):
                target = base / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            (store / "current").symlink_to(base)

            with sqlite3.connect(dbs / "verdicts.sqlite3") as db:
                db.execute("CREATE TABLE verdicts (run_id INT, attempt INT, body TEXT)")
                db.execute("CREATE TABLE assembled_proofs (gap TEXT PRIMARY KEY, run INT, certificate TEXT)")
                db.execute("INSERT INTO verdicts VALUES (1, 1, ?)", (json.dumps({
                    "lemma_id": "L-goldbach-cut-" + "a" * 24,
                    "verdict": "ACCEPTED",
                    "manifest": {"rests_on": [{"module": cut_mod, "sha256": hashlib.sha256(cut_bytes).hexdigest()}]},
                }),))
                db.execute("INSERT INTO assembled_proofs VALUES ('L-goldbach-parent', 1000000001, ?)", (json.dumps({
                    "module": static_mod,
                    "source": static_bytes.decode(),
                    "manifest": {"rests_on": [{"module": static_mod, "sha256": hashlib.sha256(static_bytes).hexdigest()}]},
                }),))

            evidence = export_records(dbs)
            tree = {static_file: git_blob(static_bytes), cut_file: git_blob(cut_bytes)}
            count = seed(store, evidence, tree, "1" * 40)
            self.assertEqual(count, 2)
            indexed = json.loads((store / "current/verified-imports.json").read_text())
            self.assertEqual(set(indexed), {static_mod, cut_mod})
