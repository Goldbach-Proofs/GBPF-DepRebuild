"""Purity, namespace, and umbrella completeness checks for ResearchSupport.Defs."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from research.build_catalogue import parse_lean_imports

REPO_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_DECL_RE = re.compile(
    r"(?<![A-Za-z0-9_'])("
    r"axiom|sorry|sorryAx|admit|opaque|unsafe|partial|"
    r"theorem|lemma|example|instance|class|"
    r"syntax|macro|macro_rules|elab|elab_rules|notation|notation3|infix|infixl|infixr|prefix|postfix|"
    r"attribute|local\s+instance|scoped\s+instance|set_option|initialize|builtin_initialize|"
    r"run_cmd|run_tac|run_elab|run_meta|by_elab|simproc|extern|implemented_by|"
    r"lcProof|lcUnreachable|native_decide|ofReduceBool|ofReduceNat|_root_"
    r")(?![A-Za-z0-9_'])"
    r"|@\[|#[a-zA-Z_]"
)
ALLOWED_DECL_RE = re.compile(r"^\s*(?:protected\s+)?(?:noncomputable\s+)?(?:def|abbrev|structure)\s+[A-Za-z_]", re.M)


def strip_lean_comments(text: str) -> str:
    """Strip line (`--`) and nested block (`/- ... -/`) comments while preserving newlines."""
    out = []
    i = 0
    n = len(text)
    depth = 0
    while i < n:
        if depth > 0:
            if text.startswith("/-", i):
                depth += 1
                i += 2
            elif text.startswith("-/", i):
                depth -= 1
                i += 2
            else:
                if text[i] == "\n":
                    out.append("\n")
                i += 1
        else:
            if text.startswith("--", i):
                while i < n and text[i] != "\n":
                    i += 1
            elif text.startswith("/-", i):
                depth += 1
                i += 2
            else:
                out.append(text[i])
                i += 1
    if depth != 0:
        raise ValueError("Unclosed block comment in Lean source")
    return "".join(out)


def validate_defs_tree(lean_dir: Path) -> list[str]:
    """Validate `ResearchSupport/Defs.lean` and all submodules under `ResearchSupport/Defs/`."""
    umbrella = lean_dir / "ResearchSupport" / "Defs.lean"
    defs_dir = lean_dir / "ResearchSupport" / "Defs"
    if not umbrella.is_file():
        raise ValueError(f"Missing umbrella module: {umbrella}")
    if not defs_dir.is_dir():
        raise ValueError(f"Missing definitions directory: {defs_dir}")

    subfiles = sorted(defs_dir.rglob("*.lean"))
    if not subfiles:
        raise ValueError("ResearchSupport/Defs/ contains no definition modules")

    expected_modules = [
        ".".join(path.relative_to(lean_dir).with_suffix("").parts)
        for path in subfiles
    ]
    umbrella_text = umbrella.read_text(encoding="utf-8")
    umbrella_imports = parse_lean_imports(umbrella_text)
    if sorted(umbrella_imports) != sorted(expected_modules):
        missing = sorted(set(expected_modules) - set(umbrella_imports))
        extra = sorted(set(umbrella_imports) - set(expected_modules))
        raise ValueError(
            f"ResearchSupport/Defs.lean must import every submodule under ResearchSupport/Defs/ "
            f"(missing={missing}, extra={extra})"
        )

    umbrella_stripped = strip_lean_comments(umbrella_text)
    for raw in umbrella_stripped.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not re.fullmatch(r"import\s+ResearchSupport\.Defs\.[A-Za-z0-9_.]+", line):
            raise ValueError(f"Umbrella ResearchSupport/Defs.lean may only contain submodule imports, got: {line!r}")

    for path, mod in zip(subfiles, expected_modules):
        text = path.read_text(encoding="utf-8")
        if "\0" in text:
            raise ValueError(f"{mod}: contains NUL byte")
        imports = parse_lean_imports(text)
        if not imports:
            raise ValueError(f"{mod}: must import Mathlib (or ResearchSupport.Defs.*)")
        for imp in imports:
            if not (
                imp == "Mathlib"
                or imp.startswith("Mathlib.")
                or imp.startswith("ResearchSupport.Defs.")
            ):
                raise ValueError(f"{mod}: forbidden import {imp!r} (only Mathlib.* and ResearchSupport.Defs.* allowed)")
            if imp == mod:
                raise ValueError(f"{mod}: self-import is not allowed")

        stripped = strip_lean_comments(text)
        if f"namespace {mod}" not in stripped or f"end {mod}" not in stripped:
            raise ValueError(f"{mod}: must wrap all declarations in `namespace {mod} ... end {mod}`")

        bad = FORBIDDEN_DECL_RE.search(stripped)
        if bad:
            raise ValueError(f"{mod}: forbidden token {bad.group(0)!r} in shared definitions module")

        if not ALLOWED_DECL_RE.search(stripped):
            raise ValueError(f"{mod}: contains no `def`, `abbrev`, or `structure` declaration")

    return expected_modules


class DefsDictionaryTests(unittest.TestCase):
    def test_repository_defs_dictionary_is_complete_and_pure(self):
        modules = validate_defs_tree(REPO_ROOT / "lean")
        self.assertGreaterEqual(len(modules), 6)
        for expected in (
            "ResearchSupport.Defs.Goldbach",
            "ResearchSupport.Defs.JoshiAbc",
            "ResearchSupport.Defs.LiLiu",
            "ResearchSupport.Defs.LogRank",
            "ResearchSupport.Defs.QuadraticPrimes",
            "ResearchSupport.Defs.TwinPrimes",
        ):
            self.assertIn(expected, modules)

    def test_purity_guard_rejects_axioms_sorries_instances_theorems_and_unmounted_files(self):
        cases = [
            ("axiom", "import Mathlib\nnamespace ResearchSupport.Defs.Sample\naxiom bad : False\ndef ok : Nat := 1\nend ResearchSupport.Defs.Sample\n"),
            ("sorry", "import Mathlib\nnamespace ResearchSupport.Defs.Sample\ndef bad : Nat := sorry\nend ResearchSupport.Defs.Sample\n"),
            ("instance", "import Mathlib\nnamespace ResearchSupport.Defs.Sample\ninstance : Inhabited Nat := ⟨0⟩\ndef ok : Nat := 1\nend ResearchSupport.Defs.Sample\n"),
            ("theorem", "import Mathlib\nnamespace ResearchSupport.Defs.Sample\ndef ok : Nat := 1\ntheorem t : True := trivial\nend ResearchSupport.Defs.Sample\n"),
            ("outside_import", "import Conjectures.Goldbach.Demo\nnamespace ResearchSupport.Defs.Sample\ndef ok : Nat := 1\nend ResearchSupport.Defs.Sample\n"),
            ("missing_namespace", "import Mathlib\ndef ok : Nat := 1\n"),
        ]
        for label, body in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                lean_dir = Path(tmp) / "lean"
                (lean_dir / "ResearchSupport" / "Defs").mkdir(parents=True)
                (lean_dir / "ResearchSupport" / "Defs.lean").write_text(
                    "import ResearchSupport.Defs.Sample\n", encoding="utf-8"
                )
                (lean_dir / "ResearchSupport" / "Defs" / "Sample.lean").write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError):
                    validate_defs_tree(lean_dir)

        with tempfile.TemporaryDirectory() as tmp:
            lean_dir = Path(tmp) / "lean"
            (lean_dir / "ResearchSupport" / "Defs").mkdir(parents=True)
            (lean_dir / "ResearchSupport" / "Defs.lean").write_text("", encoding="utf-8")
            (lean_dir / "ResearchSupport" / "Defs" / "Sample.lean").write_text(
                "import Mathlib\nnamespace ResearchSupport.Defs.Sample\ndef ok : Nat := 1\nend ResearchSupport.Defs.Sample\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "missing"):
                validate_defs_tree(lean_dir)

    def test_promoted_baseline_manifest_integrity_when_present(self):
        manifest_path = REPO_ROOT / "research" / "promoted-baseline.json"
        if not manifest_path.is_file():
            return
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("version"), 1)
        modules = data.get("modules", {})
        self.assertGreaterEqual(len(modules), 40)
        conjectures_dir = REPO_ROOT / "lean" / "Conjectures"
        has_conjectures = conjectures_dir.is_dir() and any(conjectures_dir.iterdir())
        for name, entry in modules.items():
            self.assertTrue(name.startswith("Conjectures."), name)
            self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
            # Downward-closed check over recorded outside imports
            for dep in entry.get("outside_imports", ()):
                self.assertIn(dep, modules, f"{name} depends on unpromoted outside module {dep}")
            if has_conjectures:
                import hashlib
                src = REPO_ROOT / entry["file"]
                self.assertTrue(src.is_file(), f"Missing promoted source {src}")
                self.assertEqual(hashlib.sha256(src.read_bytes()).hexdigest(), entry["sha256"], name)


if __name__ == "__main__":
    unittest.main()
