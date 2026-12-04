#!/usr/bin/env python3
"""Compute, validate, and write the SHA-256-pinned baseline promotion manifest.

High-frequency hub lemmas (`transitive_consumers >= 10`) and deep-closure community
modules (`closure_size >= 14`) — together with their full downward `Conjectures.*`
import closure — are recorded in `research/promoted-baseline.json`. When their bytes
on `main` match the pinned SHA-256 digest, `outside-guard.mjs` keeps them in the
locked outside build order (preserving clean-room containment and Jenkins artifact
caches) while exempting them from downstream callers' `MAX_OUTSIDE = 32` quota.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from research.build_catalogue import parse_lean_imports  # noqa: E402

DEFAULT_MIN_CONSUMERS = 10
DEFAULT_MIN_CLOSURE = 14
MANIFEST_PATH = REPO_ROOT / "research" / "promoted-baseline.json"
OUTSIDE_RE_PREFIX = "Conjectures."


def scan_conjectures_graph(repo_root: Path):
    """Scan all `lean/Conjectures/**/*.lean` files and return `(paths, outside_edges, digests)`."""
    conj_dir = repo_root / "lean" / "Conjectures"
    if not conj_dir.is_dir():
        raise FileNotFoundError(f"Missing directory: {conj_dir}")
    paths: dict[str, Path] = {}
    edges: dict[str, list[str]] = {}
    digests: dict[str, str] = {}
    for path in sorted(conj_dir.rglob("*.lean")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(repo_root / "lean").with_suffix("")
        if len(rel.parts) != 3:
            continue
        mod = ".".join(rel.parts)
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="strict")
        outside_imps = []
        for imp in parse_lean_imports(text):
            if imp.startswith(OUTSIDE_RE_PREFIX) and imp != mod and imp not in outside_imps:
                outside_imps.append(imp)
        paths[mod] = path
        edges[mod] = outside_imps
        digests[mod] = hashlib.sha256(raw).hexdigest()
    return paths, edges, digests


def compute_closures_and_consumers(edges: dict[str, list[str]]):
    """Return `(closures, static_trans_consumers)` over the scanned graph."""
    closures: dict[str, set[str]] = {}
    trans_consumers: Counter[str] = Counter()
    for mod in edges:
        seen: set[str] = set()
        stack = [dep for dep in edges[mod] if dep in edges]
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                stack.extend(dep for dep in edges.get(cur, ()) if dep in edges)
        closures[mod] = seen
        if not mod.startswith("Conjectures.Cuts."):
            for dep in seen:
                trans_consumers[dep] += 1
    return closures, trans_consumers


def verify_with_outside_guard(repo_root: Path, candidates: list[str]) -> set[str]:
    """Run `outside-guard.mjs cache-inventory` to ensure every promoted module passes guard rules."""
    guard = repo_root / ".github" / "scripts" / "outside-guard.mjs"
    with tempfile.TemporaryDirectory(prefix="goldbach-promote-") as tmp:
        tmp_dir = Path(tmp)
        roots_file = tmp_dir / "roots.json"
        roots_file.write_text(json.dumps(sorted(candidates)), encoding="utf-8")
        subprocess.run(
            ["node", str(guard), "cache-inventory", str(repo_root), str(roots_file), str(tmp_dir)],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        inv = json.loads((tmp_dir / "cache-inventory.json").read_text(encoding="utf-8"))
        skipped = set(inv.get("skipped", ()))
        if skipped:
            raise ValueError(f"Candidate modules rejected by outside-guard.mjs: {sorted(skipped)}")
        return set(inv.get("scopes", {}).keys())


def build_manifest(
    repo_root: Path = REPO_ROOT,
    *,
    min_consumers: int = DEFAULT_MIN_CONSUMERS,
    min_closure: int = DEFAULT_MIN_CLOSURE,
) -> dict:
    paths, edges, digests = scan_conjectures_graph(repo_root)
    closures, trans_consumers = compute_closures_and_consumers(edges)

    seeds: dict[str, str] = {}
    for mod in sorted(edges):
        if mod.startswith("Conjectures.Cuts."):
            continue
        c_cnt = trans_consumers[mod]
        cl_size = len(closures[mod]) + 1
        if c_cnt >= min_consumers and cl_size >= min_closure:
            seeds[mod] = "high_reuse_and_deep_closure"
        elif c_cnt >= min_consumers:
            seeds[mod] = "high_reuse"
        elif cl_size >= min_closure:
            seeds[mod] = "deep_closure"

    promoted_set = set(seeds)
    for seed in list(seeds):
        for dep in closures[seed]:
            if dep not in paths:
                raise ValueError(f"Seed {seed} depends on missing outside module {dep}")
            promoted_set.add(dep)

    # Verify all downward-closed modules pass outside-guard.mjs
    verify_with_outside_guard(repo_root, sorted(promoted_set))

    modules_out = {}
    for mod in sorted(promoted_set):
        direct_outside = [dep for dep in edges[mod] if dep in paths]
        for dep in direct_outside:
            if dep not in promoted_set:
                raise AssertionError(f"Downward closure broken: {mod} -> {dep}")
        modules_out[mod] = {
            "file": paths[mod].relative_to(repo_root).as_posix(),
            "sha256": digests[mod],
            "reason": seeds.get(mod, "closure_dependency"),
            "transitive_consumers": trans_consumers[mod],
            "closure_size": len(closures[mod]) + 1,
            "outside_imports": direct_outside,
        }

    return {
        "version": 1,
        "criteria": {
            "min_transitive_consumers": min_consumers,
            "min_closure_size": min_closure,
        },
        "summary": {
            "seed_count": len(seeds),
            "module_count": len(modules_out),
        },
        "modules": modules_out,
    }


def check_manifest(repo_root: Path = REPO_ROOT, manifest_path: Path = MANIFEST_PATH) -> dict:
    if not manifest_path.is_file():
        raise ValueError(f"Missing baseline manifest: {manifest_path}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("modules"), dict):
        raise ValueError("Invalid promoted-baseline.json schema")
    modules = data["modules"]
    conj_dir = repo_root / "lean" / "Conjectures"
    has_sources = conj_dir.is_dir() and any(conj_dir.iterdir())
    for mod, info in modules.items():
        if not mod.startswith(OUTSIDE_RE_PREFIX):
            raise ValueError(f"Invalid promoted module name: {mod}")
        for dep in info.get("outside_imports", ()):
            if dep not in modules:
                raise ValueError(f"Promoted module {mod} has unpromoted dependency {dep}")
        if has_sources:
            src = repo_root / info["file"]
            if not src.is_file():
                raise ValueError(f"Missing source file for promoted module {mod}: {src}")
            actual = hashlib.sha256(src.read_bytes()).hexdigest()
            if actual != info["sha256"]:
                raise ValueError(f"SHA-256 mismatch for {mod}: expected {info['sha256']}, got {actual}")
    if has_sources:
        verify_with_outside_guard(repo_root, sorted(modules))
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-consumers", type=int, default=DEFAULT_MIN_CONSUMERS)
    parser.add_argument("--min-closure", type=int, default=DEFAULT_MIN_CLOSURE)
    parser.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="write research/promoted-baseline.json")
    mode.add_argument("--check", action="store_true", help="validate existing manifest against repo")
    mode.add_argument("--stats", action="store_true", help="print summary of promoted baseline modules")
    args = parser.parse_args(argv)

    if args.check:
        data = check_manifest(REPO_ROOT, args.manifest)
        print(
            f"OK: {data['summary']['module_count']} promoted baseline modules verified "
            f"({data['summary']['seed_count']} seeds)."
        )
        return 0

    manifest = build_manifest(
        REPO_ROOT,
        min_consumers=args.min_consumers,
        min_closure=args.min_closure,
    )
    if args.write:
        args.manifest.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(
            f"Wrote {args.manifest.relative_to(REPO_ROOT)}: "
            f"{manifest['summary']['seed_count']} seeds -> "
            f"{manifest['summary']['module_count']} downward-closed baseline modules."
        )
        return 0

    # Default / --stats output
    print(
        f"Promoted baseline candidates (consumers >= {args.min_consumers} or closure >= {args.min_closure}): "
        f"{manifest['summary']['seed_count']} seeds -> {manifest['summary']['module_count']} modules"
    )
    top = sorted(
        manifest["modules"].items(),
        key=lambda kv: (-kv[1]["transitive_consumers"], -kv[1]["closure_size"], kv[0]),
    )[:15]
    for mod, info in top:
        print(
            f"  {mod:58s} reason={info['reason']:27s} "
            f"consumers={info['transitive_consumers']:2d} closure={info['closure_size']:2d}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
