"""Seed global import permissions from official desk records and an exact main Git tree."""

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from merge_proofs import git_blob, snapshot_for
from verdict_manifest import PROOF_MODULE, module_path

CUT_ARTIFACT_MODULE = re.compile(r"Conjectures\.Cuts\.(?:Task|Cut|Refute)[0-9a-f]{24}")


def export_records(directory):
    records = {}
    for path in directory.glob("*.sqlite3"):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
                for body, in db.execute("SELECT body FROM verdicts WHERE json_extract(body,'$.verdict')='ACCEPTED'"):
                    record = json.loads(body)
                    for item in (record.get("manifest") or {}).get("rests_on", []):
                        mod = item["module"]
                        if PROOF_MODULE.fullmatch(mod):
                            records.setdefault(record["lemma_id"], {}).setdefault(mod, set()).add(item["sha256"])
                            if CUT_ARTIFACT_MODULE.fullmatch(mod):
                                records.setdefault("__cuts__", {}).setdefault(mod, set()).add(item["sha256"])
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='assembled_proofs'").fetchone():
                for gap, cert_raw in db.execute("SELECT gap, certificate FROM assembled_proofs"):
                    cert = json.loads(cert_raw)
                    mod = cert.get("module", "")
                    if not PROOF_MODULE.fullmatch(mod):
                        continue
                    for item in (cert.get("manifest") or {}).get("rests_on", []):
                        if item.get("module") == mod and "sha256" in item:
                            records.setdefault(gap, {}).setdefault(mod, set()).add(item["sha256"])
                    if isinstance(cert.get("source"), str):
                        digest = hashlib.sha256(cert["source"].encode("utf-8")).hexdigest()
                        records.setdefault(gap, {}).setdefault(mod, set()).add(digest)
    return {gap: {m: sorted(values) for m, values in modules.items()} for gap, modules in records.items()}


def seed(store, evidence, tree, revision):
    store = store.resolve(strict=True)
    base = (store / "current").resolve(strict=True)
    tasks = json.loads((base / "research/gaps.json").read_bytes())["gaps"]
    for desk in json.loads((base / "research/problems.json").read_bytes()).values():
        tasks.extend(desk["gaps"])
    index = {}

    def _try_register(module, allowed_digests):
        if not PROOF_MODULE.fullmatch(module) or not allowed_digests:
            return
        rel = "lean/" + module_path(module)
        path = base / rel
        if path.is_symlink() or not path.is_file():
            return
        source = path.read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        if digest in allowed_digests and tree.get(rel) == git_blob(source):
            index[module] = digest

    for task in tasks:
        module = task["module"]
        if task.get("file") != "lean/" + module_path(module):
            continue
        _try_register(module, evidence.get(task["id"], {}).get(module, []))

    # Preserve dynamic Cut/Task/Refute modules and assembled modules present on main & snapshot.
    for bucket in evidence.values():
        for module, digests in bucket.items():
            if module not in index and (CUT_ARTIFACT_MODULE.fullmatch(module) or module.startswith("Conjectures.")):
                _try_register(module, digests)

    if not index:
        raise ValueError("No matching accepted and merged modules")
    with snapshot_for(store, base, revision) as stage:
        path = stage / "verified-imports.json"
        path.unlink(missing_ok=True)
        path.write_text(json.dumps(index, sort_keys=True, indent=2) + "\n", encoding="ascii")
    return len(index)


if __name__ == "__main__":
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("export").add_argument("desk_databases", type=Path)
    load = sub.add_parser("seed")
    for arg in ("store", "evidence", "tree"):
        load.add_argument(arg, type=Path)
    load.add_argument("revision")
    args = parser.parse_args()
    if args.action == "export":
        json.dump(export_records(args.desk_databases), sys.stdout)
    else:
        print(seed(args.store, json.loads(args.evidence.read_bytes()), json.loads(args.tree.read_bytes()), args.revision))
