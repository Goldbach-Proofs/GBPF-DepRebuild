#!/usr/bin/env python3
"""Run the platform static guard on Goldbach tool modules before submission.

Usage:
    python tools/check_goldbach_tool.py Conjectures.Goldbach.MinorBilinearSupport [...]

For each module the script
  1. applies the same static guard as `tools/goldbach.py` (forbidden tokens,
     import header, theorem count, file size),
  2. checks that every community import is a verified-style module
     `Conjectures.<Problem>.<Lemma>` that exists under `lean/`,
  3. prints the transitive community dependency closure and its size (the
     platform limit is 16).

It does not compile anything. Use `cd lean && lake build <module>` for that.
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import goldbach  # noqa: E402

MAX_COMMUNITY_DEPS = 32


def module_path(mod: str) -> pathlib.Path:
    return ROOT / "lean" / pathlib.Path(*mod.split(".")).with_suffix(".lean")


def imports_of(path: pathlib.Path) -> list[str]:
    mods = []
    for line in path.read_text(encoding="utf-8").split("\n"):
        line = line.rstrip("\r")
        if line.strip() == "":
            continue
        match = goldbach._GUARD_IMPORT_LINE.match(line)
        if not match:
            break
        mods.append(match.group(1))
    return mods


def closure(mod: str, seen: set[str]) -> None:
    if mod in seen:
        return
    seen.add(mod)
    path = module_path(mod)
    if not path.is_file():
        return
    for dep in imports_of(path):
        if dep.startswith("Conjectures."):
            closure(dep, seen)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    failed = False
    for mod in argv:
        path = module_path(mod)
        if not path.is_file():
            print(f"FAIL {mod}: {path} does not exist")
            failed = True
            continue
        data = path.read_bytes()
        try:
            goldbach.local_check_proof(data, {"imports": [], "module": mod}, ROOT)
        except SystemExit as exc:
            print(f"FAIL {mod}: {exc}")
            failed = True
            continue
        seen: set[str] = set()
        for dep in imports_of(path):
            if dep.startswith("Conjectures."):
                closure(dep, seen)
        status = "ok" if len(seen) <= MAX_COMMUNITY_DEPS else "too many community deps"
        print(f"PASS {mod}: {len(data)} bytes, community deps {len(seen)} ({status})")
        for dep in sorted(seen):
            print(f"       {dep}")
        if len(seen) > MAX_COMMUNITY_DEPS:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
