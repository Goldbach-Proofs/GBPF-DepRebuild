"""Warm the CI proof caches. Run with no arguments for a full sweep, or pass individual module names."""

import argparse
import errno
import hashlib
import json
import logging
import os
import subprocess
import tempfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from kernel_replay_cache import snapshot_generation
from prepare_proof import guard
from verdict_manifest import GRH_MODULE, GRH_SRC, MODULE, PROOF_MODULE, module_path
from verify_proof import KProofWorker, check_cache


def load_promoted_hashes(base):
    promoted_path = base / "research/promoted-baseline.json"
    if not promoted_path.is_file():
        return {}
    data = json.loads(promoted_path.read_bytes())
    modules = data.get("modules", {}) if data.get("version") == 1 else {}
    return {
        mod: info["sha256"]
        for mod, info in modules.items()
        if isinstance(info, dict) and isinstance(info.get("sha256"), str)
    }


def load_verified(base):
    verified = dict(json.loads((base / "verified-imports.json").read_bytes()))
    for mod, sha in load_promoted_hashes(base).items():
        verified.setdefault(mod, sha)
    return verified


def targets(base, verified):
    """Start with the common GRH root, promoted baseline hubs, then remaining community modules and GRH roots."""
    grh = base / "lean" / GRH_SRC
    if (grh / "Main.lean").is_file():
        yield ("Main",)
    promoted = sorted(load_promoted_hashes(base))
    yield from ((name,) for name in promoted)
    promoted_set = set(promoted)
    yield from ((name,) for name in sorted(verified) if name not in promoted_set)
    for gap in json.loads((base / "research/gaps.json").read_bytes())["gaps"]:
        names = tuple(gap.get("imports", []))
        if any(PROOF_MODULE.fullmatch(n) or GRH_MODULE.fullmatch(n) for n in names):
            yield names
    for path in sorted(grh.rglob("*.lean")):
        name = ".".join(path.relative_to(grh).with_suffix("").parts)
        if GRH_MODULE.fullmatch(name):
            yield (name,)


def warm(base, verified, names, work, toolchain, ownership):
    for name in names:
        if not MODULE.fullmatch(name) or (PROOF_MODULE.fullmatch(name) and name not in verified):
            raise ValueError(f"unregistered cache target: {name}")
    # Use the production guard to obtain the exact build order. The synthetic module
    # is only a name for the guard's self-import check; no leaf is compiled or judged.
    guard_dir = work / "guard"
    guard_dir.mkdir()
    os.chown(guard_dir, 1000, 1000)
    (guard_dir / "imports.json").write_text(json.dumps(names))
    probe = "Conjectures.Warmup.CacheProbe"
    while (base / "lean" / module_path(probe)).exists():
        probe += "X"
    guard(base, guard_dir, "closure", "/base", "/input/imports.json", "lean/" + module_path(probe), "/input",
          quiet=True)
    project = base / "lean"
    check_cache(project, guard_dir)
    dependencies = (guard_dir / "outside-build-order.txt").read_text().splitlines()
    for name in dependencies:
        if not PROOF_MODULE.fullmatch(name):
            raise ValueError(f"invalid community dependency: {name}")
        source = project / module_path(name)
        if name in verified:
            if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != verified[name]:
                raise ValueError(f"verified source changed: {name}")
    exports = work / "exports"
    exports.mkdir()
    KProofWorker.prepare_dependencies(dependencies, guard_dir, project, toolchain, ownership, exports, warm=True)


def warm_group(base, verified, names, cache, root):
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        warm(base, verified, names, Path(temp), root / "toolchains/lean-4.36.0",
             root / "controller/build-ownership.sh")


def sweep(current, cache, root, modules, jobs=1):
    base = current.resolve(strict=True)
    generation = snapshot_generation(base)
    verified = load_verified(base)
    groups = list(dict.fromkeys(((n,) for n in modules) if modules else targets(base, verified)))
    started = finished = failed = 0
    pending = {}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        while finished < len(groups):
            active = current.resolve(strict=True)
            if active != base:
                if snapshot_generation(active) != generation:
                    logging.info("Verifier baseline changed; finishing active groups before restarting")
                    return None
                verified = load_verified(active)
                base = active
            while started < len(groups) and len(pending) < jobs:
                names = groups[started]
                started += 1
                logging.info("[%d/%d] %s", started, len(groups), ", ".join(names))
                pending[pool.submit(warm_group, base, verified, names, cache, root)] = names
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                names = pending.pop(future)
                try:
                    future.result()
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    failed += 1
                    logging.warning("Could not warm %s: %s", ", ".join(names), exc)
                    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                        return 1
                finished += 1
                logging.info("Finished %d/%d groups (%d incomplete): %s", finished, len(groups), failed,
                             ", ".join(names))
    if snapshot_generation(current.resolve(strict=True)) != generation:
        return None
    logging.info("Warmed %d/%d groups; %d incomplete", len(groups) - failed, len(groups), failed)
    return int(failed != 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=2, help="number of concurrent groups (default: 2)")
    parser.add_argument("modules", nargs="*", help="optional individual modules to warm")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if any(not (GRH_MODULE.fullmatch(n) or PROOF_MODULE.fullmatch(n)) for n in args.modules):
        parser.error("expected a GRH or registered community module")
    os.umask(0o022)  # Match the runner: read-only inputs must be readable by its sandbox user.
    root = Path("/opt/goldbach-ci")
    current = Path(os.environ.get("GOLDBACH_TRUSTED_BASE", root / "proof-bases/current"))
    cache = Path(os.environ.setdefault("GOLDBACH_LEAN_DEP_CACHE", "/var/cache/goldbach-lean-deps"))
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    while True:
        status = sweep(current, cache, root, args.modules, args.jobs)
        if status is not None:
            return status


if __name__ == "__main__":
    raise SystemExit(main())
