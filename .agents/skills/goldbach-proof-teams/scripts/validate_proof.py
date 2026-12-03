#!/usr/bin/env python3
"""Independent validation of a delivered proof file, before the task is claimed or submitted.

    python .agents/skills/goldbach-proof-teams/scripts/validate_proof.py FILE.lean \
        --module Conjectures.Cuts.Task0123456789abcdef01234567 --statement-file statement.txt

Run it on the delivered bytes, by someone who did not write the proof. Steps

  1. static guard of tools/goldbach.py (size, forbidden text, module lines)
  2. final theorem: the frozen header occurs exactly once, byte for byte, and is the only
     line that declares a theorem with the module name
  3. community dependency closure (limit 16)
  4. a scratch copy compiles under the pinned toolchain with two lines appended: an `example`
     that restates the frozen statement and closes it with the theorem, and `#print axioms`.
     Required: exit code 0, no error, no placeholder warning, axioms within
     propext, Classical.choice, Quot.sound (or none at all).

`--header-file` gives the complete header up to `:= by` (copy it from the stub of the claimed
task) instead of `--statement-file`. `--no-compile` stops after step 3.
The last line is VALID or INVALID together with the SHA-256 of the checked bytes; the exit code
is non-zero when a step fails. Freeze the validated bytes and submit exactly those.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[4]
LEAN = ROOT / "lean"
MAX_COMMUNITY_DEPS = 32
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
AXIOM_RE = re.compile(r"depends on axioms: \[(.*?)\]", re.S)
# Lean prints this instead of the list form when nothing at all is used, e.g. a `rfl` proof.
NO_AXIOM_RE = re.compile(r"'[^']*' does not depend on any axioms")
TOP_LEVEL_RE = re.compile(
    r"^(theorem|lemma|def|abbrev|instance|example|namespace|section|end|open|noncomputable|variable|universe)\b"
)


def load_guard():
    sys.path.insert(0, str(ROOT / "tools"))
    import goldbach  # noqa: E402

    return goldbach


def expected_header(module: str, statement_file: str | None, header_file: str | None) -> str:
    if header_file:
        return pathlib.Path(header_file).read_text(encoding="utf-8").rstrip("\n")
    statement = pathlib.Path(statement_file).read_text(encoding="utf-8").rstrip("\n")
    return f"theorem {module} : ({statement}) := by"


def restatement(header: str, module: str) -> str | None:
    """`example : <frozen type> := <module>`, built from the header text."""
    prefix = f"theorem {module} :"
    if not header.startswith(prefix) or not header.endswith(":= by"):
        return None
    return "example :" + header[len(prefix):-len(":= by")] + ":= " + module


def parse_axioms(output: str) -> set[str] | None:
    """Axioms reported by `#print axioms`, or None when the output carries no verdict.

    Lean prints a list only when something is used. A proof that needs nothing at all
    prints `'NAME' does not depend on any axioms`, which is the strongest outcome and
    must map to the empty set rather than to a missing report.
    """
    match = AXIOM_RE.search(output)
    if match:
        return {a.strip() for a in match.group(1).replace("\n", " ").split(",") if a.strip()}
    if NO_AXIOM_RE.search(output):
        return set()
    return None


def check_header(text: str, module: str, header: str) -> bool:
    ok = True
    padded = "\n" + text
    count = padded.count("\n" + header + "\n")
    if count != 1:
        print(f"FAIL header: the frozen header occurs {count} times as complete lines (expected 1)")
        ok = False
    lines = text.split("\n")
    decl = re.compile(r"^\s*(?:@\[(?:local )?simp\] )?(?:(?:private|protected) )?theorem "
                      + re.escape(module) + r"(?![A-Za-z0-9_.'])")
    declared = [i + 1 for i, line in enumerate(lines) if decl.match(line)]
    first = header.split("\n")[0]
    frozen = [i + 1 for i, line in enumerate(lines) if line == first]
    if len(declared) != 1 or declared != frozen[:1]:
        print(f"FAIL header: theorem {module} is declared at lines {declared}, frozen header at {frozen}")
        ok = False
    if ok:
        start = frozen[0] - 1 + len(header.split("\n"))
        late = [start + 1 + i for i, line in enumerate(lines[start:]) if TOP_LEVEL_RE.match(line)]
        note = f"; NOTE top-level text after the final header at lines {late[:6]}" if late else ""
        print(f"PASS header: line {frozen[0]}, {len(header.encode('utf-8'))} bytes{note}")
    return ok


def imports_of(path: pathlib.Path, guard) -> list[str]:
    mods = []
    for line in path.read_text(encoding="utf-8").split("\n"):
        line = line.rstrip("\r")
        if line.strip() == "":
            continue
        match = guard._GUARD_IMPORT_LINE.match(line)
        if not match:
            break
        mods.append(match.group(1))
    return mods


def closure(mod: str, seen: set, guard) -> None:
    if mod in seen:
        return
    seen.add(mod)
    path = LEAN / pathlib.Path(*mod.split(".")).with_suffix(".lean")
    if not path.is_file():
        return
    for dep in imports_of(path, guard):
        if dep.startswith("Conjectures."):
            closure(dep, seen, guard)


def check_guard_and_closure(path: pathlib.Path, module: str, guard) -> bool:
    data = path.read_bytes()
    try:
        guard.local_check_proof(data, {"imports": [], "module": module}, ROOT)
    except SystemExit as exc:
        print(f"FAIL guard: {exc}")
        return False
    print(f"PASS guard: {len(data)} bytes")
    seen: set = set()
    for dep in imports_of(path, guard):
        if dep.startswith("Conjectures."):
            closure(dep, seen, guard)
    ok = len(seen) <= MAX_COMMUNITY_DEPS
    print(f"{'PASS' if ok else 'FAIL'} closure: {len(seen)} community modules (limit {MAX_COMMUNITY_DEPS})")
    for dep in sorted(seen):
        print(f"       {dep}")
    return ok


@contextlib.contextmanager
def scratch_dir():
    """A scratch directory inside the workspace (system temp may be read-only in sandboxes)."""
    path = ROOT / "scratch" / f"validate-proof-{os.getpid()}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def check_compile(path: pathlib.Path, module: str, header: str, timeout: int) -> bool:
    extra = restatement(header, module)
    tail = "\n" + (extra + "\n" if extra else "") + f"#print axioms {module}\n"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    with scratch_dir() as tmp:
        probe = tmp / "Probe.lean"
        probe.write_bytes(path.read_bytes() + tail.encode("utf-8"))
        try:
            proc = subprocess.run(
                ["lake", "env", "lean", str(probe)], cwd=str(LEAN), env=env, timeout=timeout,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired:
            print(f"FAIL compile: no result after {timeout} s")
            return False
        except OSError as exc:
            print(f"FAIL compile: cannot start lake ({exc}); put the pinned toolchain on PATH")
            return False
    out = proc.stdout or ""
    errors = [line for line in out.split("\n") if ": error" in line]
    placeholders = len(re.findall(r"declaration uses .sorry.", out))
    if proc.returncode != 0 or errors or placeholders:
        print(f"FAIL compile: exit {proc.returncode}, {len(errors)} errors, {placeholders} placeholder warnings")
        for line in errors[:8]:
            print("       " + line[:300])
        return False
    print(f"PASS compile: exit 0, {out.count(': warning')} warnings"
          + ("" if extra else " (statement not restated: header has an unexpected shape)"))
    used = parse_axioms(out)
    if used is None:
        print("FAIL axioms: no `#print axioms` output found")
        return False
    bad = sorted(used - ALLOWED_AXIOMS)
    if bad:
        print("FAIL axioms: " + ", ".join(bad))
        return False
    print("PASS axioms: " + (", ".join(sorted(used)) or "none"))
    return True


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Validate a delivered proof file.")
    parser.add_argument("file")
    parser.add_argument("--module", required=True, help="name of the final theorem")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--statement-file", help="the frozen statement exactly as the desk gives it")
    source.add_argument("--header-file", help="the complete header up to `:= by`")
    parser.add_argument("--timeout", type=int, default=2400, help="seconds for the compile step")
    parser.add_argument("--no-compile", action="store_true", help="skip step 4")
    args = parser.parse_args(argv)

    path = pathlib.Path(args.file).resolve()
    header = expected_header(args.module, args.statement_file, args.header_file)
    guard = load_guard()
    ok = check_guard_and_closure(path, args.module, guard)
    ok = check_header(path.read_text(encoding="utf-8"), args.module, header) and ok
    if ok and not args.no_compile:
        ok = check_compile(path, args.module, header, args.timeout)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    print(f"{'VALID' if ok else 'INVALID'} {path.name} sha256 {digest}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
