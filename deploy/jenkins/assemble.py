"""Replay one complete cut against an immutable snapshot of merged, accepted proofs."""
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

from desk_verdict import signed_post, signed_request
from prepare_proof import guard
from verdict_manifest import PROOF_MODULE, module_path
from verify_proof import verify

ASSEMBLED_MARKER = "-- goldbach-assembled-proof"
ASSEMBLY_OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS assembly_publications (
    plan_hash TEXT PRIMARY KEY,
    lemma_id TEXT NOT NULL,
    run_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    target_module TEXT NOT NULL,
    path TEXT NOT NULL,
    source BLOB NOT NULL,
    manifest TEXT NOT NULL,
    contributors TEXT NOT NULL,
    state TEXT NOT NULL,
    revision TEXT,
    attempts INTEGER NOT NULL,
    retry_at INTEGER NOT NULL
)
"""


def initialize_assembly_outbox(db):
    db.execute(ASSEMBLY_OUTBOX_SCHEMA)


def _collect_contributors(node, seen=None):
    if seen is None:
        seen = []
    handle = node.get("handle")
    if isinstance(handle, str) and handle.strip() and handle not in seen:
        seen.append(handle)
    for child in node.get("premises", ()):
        _collect_contributors(child, seen)
    return seen


def enqueue_assembly_publication(db, plan, result):
    initialize_assembly_outbox(db)
    module = plan.get("target_module") or ("Conjectures.Cuts.Assembly" + result["plan_hash"][:24])
    path = plan.get("target_file") or ("lean/" + module_path(module))
    contributors = _collect_contributors(plan.get("proof", {}))
    source_bytes = result["source"].encode("utf-8") if isinstance(result["source"], str) else result["source"]
    with db:
        db.execute(
            """INSERT OR IGNORE INTO assembly_publications
               (plan_hash, lemma_id, run_id, kind, target_module, path, source, manifest,
                contributors, state, revision, attempts, retry_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, 0, 0)""",
            (
                result["plan_hash"],
                plan["parent"],
                plan["run"],
                plan.get("kind", "cut"),
                module,
                path,
                source_bytes,
                json.dumps(result["manifest"], separators=(",", ":")),
                json.dumps(contributors),
            ),
        )


def prepare_assembly(plan, base, work):
    key = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    module = plan.get("target_module") or ("Conjectures.Cuts.Assembly" + key[:24])
    file = plan.get("target_file") or ("lean/" + module_path(module))
    if not PROOF_MODULE.fullmatch(module) or file != "lean/" + module_path(module):
        raise ValueError("Invalid target proof module for assembly")
    imports = {}

    def application(node):
        name = node["module"]
        if not PROOF_MODULE.fullmatch(name):
            raise ValueError("Invalid certified proof module")
        if imports.setdefault(name, node["sha256"]) != node["sha256"]:
            raise ValueError("Conflicting certificates for one module")
        children = [application(child) for child in node.get("premises", [])]
        if children:
            return "(" + " ".join([f"@{name}", *children]) + ")"
        return f"@{name}"

    term = application(plan["proof"])
    for name, digest in imports.items():
        source = base / "lean" / module_path(name)
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Trusted snapshot differs from accepted {name}")
    source = ("import Mathlib\n" + "".join(f"import {name}\n" for name in imports)
              + f"\n{ASSEMBLED_MARKER}\ntheorem {module} : ({plan['statement']}) :=\n  {term}\n")
    (work / "pr.module").write_text(module)
    (work / "statement.txt").write_text(plan["statement"])
    (work / "proof.lean").write_text(source)
    (work / "imports.json").write_text(json.dumps(list(imports)))
    return key, file, source


def assemble(plan, base, work, toolchain, ownership_check):
    key, file, source = prepare_assembly(plan, base, work)
    os.chown(work, 1000, 1000)
    guard(base, work, "assembly-closure", "/base", "/input/imports.json", file, "/input", timeout=120)
    manifest = verify(file, work, base / "lean", toolchain, ownership_check)
    return {"parent": plan["parent"], "run": plan["run"], "plan_hash": key,
            "source": source, "manifest": manifest}


def poll(slots, base, root, url, secret_file, *, database=None, schedule_dir=None):
    cursor = ["", 0]
    failures = 0
    while True:
        delay = 30
        try:
            secret = Path(secret_file).read_bytes().strip()
            reply = signed_request(url + "/assembly-next", secret, json.dumps({"after": cursor}).encode())
            plan, cursor = reply["plan"], reply["cursor"]
            if plan:
                delay = 1
                with slots, tempfile.TemporaryDirectory(prefix="goldbach-assembly-") as temporary:
                    result = assemble(plan, base.resolve(strict=True), Path(temporary),
                                      root / "toolchains/lean-4.36.0", root / "controller/build-ownership.sh")
                signed_post(url + "/assembly-complete", secret, json.dumps(result).encode(), {"status": "stored"})
                if database:
                    with closing(sqlite3.connect(database, timeout=15)) as db:
                        enqueue_assembly_publication(db, plan, result)
                    if schedule_dir and Path(schedule_dir).is_dir():
                        (Path(schedule_dir) / "next").touch()
            failures = 0
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            failures = min(failures + 1, 4)
            delay = min(300, 30 * (2 ** (failures - 1)))
            logging.exception("Deferred cut assembly at %s (retry in %ss)", cursor, delay)
        time.sleep(delay)
