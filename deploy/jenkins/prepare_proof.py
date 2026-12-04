"""Prepare a one-file GitHub proof against an immutable, trusted task catalogue."""

import json
import os
import hashlib
import re
import subprocess
from pathlib import Path
from urllib.parse import urlencode

from desk_verdict import open_with_retry

from github_revision import REPO, SHA, StaleDelivery, pull_request
from proof_blob import proof_blob
from verdict_manifest import GRH_MODULE, PROOF_MODULE, module_path


class ProofRefused(ValueError):
    """The proof guard rejected the input before Lean ran."""


def grh_enabled():
    return os.environ.get("GOLDBACH_GRH_ENABLED") == "1"


def check_grh_imports(modules):
    if grh_enabled():
        return
    if any(
        module in {"ResearchSupport.GRH", "ResearchSupport.GRHSource"}
        or module.startswith("ResearchSupport.GRHSource.")
        or GRH_MODULE.fullmatch(module)
        for module in modules
    ):
        raise ValueError("GRH imports are unavailable for proof submissions")


def allow_verified_imports(base, work):
    verified = {}
    index = base / "verified-imports.json"
    if index.exists():
        verified.update(json.loads(index.read_bytes()))
    promoted = base / "research" / "promoted-baseline.json"
    if promoted.exists():
        for mod, info in json.loads(promoted.read_bytes()).get("modules", {}).items():
            if isinstance(info, dict) and isinstance(info.get("sha256"), str):
                verified.setdefault(mod, info["sha256"])
    if not verified:
        return
    permissions = work / "imports.json"
    allowed = set(json.loads(permissions.read_bytes()))
    # Select only requested modules. The guard still parses and validates the full file.
    for match in re.finditer(rb"^import ([A-Za-z0-9_.]+)[ \t]*\r?$",
                             (work / "proof.lean").read_bytes(), re.MULTILINE):
        name = match[1].decode("ascii")
        if name in allowed or not PROOF_MODULE.fullmatch(name) or name not in verified:
            continue
        source = base / "lean" / module_path(name)
        if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != verified[name]:
            raise ValueError(f"Verified import source differs from the accepted proof: {name}")
        allowed.add(name)
    permissions.write_text(json.dumps(sorted(allowed)), encoding="utf-8")


def generated_task(module):
    match = re.fullmatch(r"Conjectures\.Cuts\.(Task|Cut|Refute)[0-9a-f]{24}", module)
    if not match:
        raise ValueError("Invalid generated module")
    desk = os.environ.get("GOLDBACH_DESK_URL", "https://www.movan.tech/goldbach/api/desk")
    url = desk.rstrip("/") + "/task?" + urlencode({"module": module})
    _, data = open_with_retry(url)
    if len(data) > 262144:
        raise ValueError("Oversized Desk task descriptor")
    receipt = json.loads(data)
    kind = {"Task": "prove", "Cut": "cut", "Refute": "refute"}[match[1]]
    if receipt["gap"]["module"] != module or receipt["kind"] != kind:
        raise ValueError("Invalid Desk task descriptor")
    return receipt


def guard(base, work, *args, quiet=False, timeout=30):
    result = subprocess.run([
        "docker", "run", "--rm", "--pull", "never", "--runtime", "runsc",
        "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--memory", "512m",
        "--mount", f"type=bind,source={base},target=/base,readonly",
        "--mount", f"type=bind,source={work},target=/input",
        "--entrypoint", "node", "goldbach-site-agent:site-check",
        "/base/.github/scripts/outside-guard.mjs", *args,
    ], stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode or not quiet:
        report_guard_result(result)


def prepare(app, number, expected_head, base, work):
    if not SHA.fullmatch(expected_head):
        raise ValueError("Expected a full PR head SHA")
    pr = pull_request(app, number)
    if pr["head"]["sha"] != expected_head or pr["state"] != "open":
        raise StaleDelivery("PR is no longer open at the queued revision")
    if pr["changed_files"] != 1:
        # GitHub recomputes a pull request's diff asynchronously and can report a transient
        # count right after a push; read it once more before refusing the submission.
        pr = pull_request(app, number)
    if pr["changed_files"] != 1:
        raise ValueError("Proof PR must change exactly one file")
    files = app.request("GET", f"{REPO}/pulls/{number}/files?per_page=2")
    commit = app.request("GET", f"{REPO}/git/commits/{expected_head}")
    tree_sha = commit["tree"]["sha"]
    if commit["sha"] != expected_head or not SHA.fullmatch(tree_sha):
        raise ValueError("GitHub returned a different proof commit")
    tree = app.request("GET", f"{REPO}/git/trees/{tree_sha}?recursive=1")
    current = pull_request(app, number)
    if (current["head"]["sha"] != expected_head or current["state"] != "open"
            or current["base"]["sha"] != pr["base"]["sha"]):
        raise StaleDelivery("PR changed during proof preparation")

    research = base / "research"
    gaps = json.loads((research / "gaps.json").read_text(encoding="utf-8"))["gaps"]
    for problem in json.loads((research / "problems.json").read_text(encoding="utf-8")).values():
        gaps.extend(problem["gaps"])
    for name, data in {"pr": pr, "files": files, "tree": tree, "gaps": {"gaps": gaps}}.items():
        (work / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

    os.chown(work, 1000, 1000)
    guard(base, work, "pr", "/input/pr.json", "/input/files.json", "/input/tree.json",
          "CGandGameEngineLearner/goldbach-proofs", "main", "/input")
    file = (work / "pr.file").read_text().strip()
    blob = (work / "pr.blob").read_text().strip()
    size = int((work / "pr.size").read_text())
    kind = "prove"
    module = (work / "pr.module").read_text().strip()
    if module.startswith("Conjectures.Cuts.") and not any(g["file"] == file for g in gaps):
        receipt = generated_task(module)
        kind = receipt["kind"]
        (work / "gaps.json").write_text(json.dumps({"gaps": [receipt["gap"]]}))
    guard(base, work, "gap-of-file", "/input/gaps.json", file, "/input")
    (work / "task.kind").write_text(kind)
    (work / "proof.lean").write_bytes(proof_blob(app, blob, size))
    allow_verified_imports(base, work)
    guard(base, work, "imports", "/input/proof.lean", "/input/imports.json", "/input/build-imports.json")
    check_grh_imports(json.loads((work / "build-imports.json").read_text(encoding="utf-8")))
    guard(base, work, "closure", "/base", "/input/build-imports.json", file, "/input")
    check_grh_imports((work / "base-imports.txt").read_text(encoding="utf-8").splitlines())
    return file


MAX_SOURCE_BYTES = 2 * 1024 * 1024


def prepare_bundle(bundle_dir, base, work):
    ticket = json.loads((bundle_dir / "ticket.json").read_text(encoding="utf-8"))
    file = ticket.get("file", "")
    module = ticket.get("module", "")
    kind = ticket.get("kind", "prove")
    gap_id = ticket.get("gap", "")
    expected_source = ticket.get("source_sha256", "")
    expected_kproof = ticket.get("kproof_sha256")
    expected_statement = ticket.get("statement_sha256", "")
    if (not isinstance(file, str) or not isinstance(module, str)
            or not PROOF_MODULE.fullmatch(module) or file != "lean/" + module_path(module)
            or kind not in {"prove", "cut", "refute"}):
        raise ValueError("Invalid registered bundle task target")

    source_path = bundle_dir / "proof.lean"
    if not source_path.is_file() or source_path.is_symlink():
        raise ValueError("Missing uploaded proof source")
    proof_bytes = source_path.read_bytes()
    if len(proof_bytes) == 0 or len(proof_bytes) > MAX_SOURCE_BYTES:
        raise ProofRefused("proof file must be non-empty and at most 2 MiB")
    if hashlib.sha256(proof_bytes).hexdigest() != expected_source:
        raise ValueError("Uploaded proof source hash differs from registered ticket")

    research = base / "research"
    gaps = json.loads((research / "gaps.json").read_text(encoding="utf-8"))["gaps"]
    for problem in json.loads((research / "problems.json").read_text(encoding="utf-8")).values():
        gaps.extend(problem["gaps"])
    if module.startswith("Conjectures.Cuts.") and not any(g["file"] == file for g in gaps):
        receipt = generated_task(module)
        if receipt["kind"] != kind:
            raise ValueError("Bundle task kind differs from Desk task descriptor")
        (work / "gaps.json").write_text(json.dumps({"gaps": [receipt["gap"]]}), encoding="utf-8")
    else:
        (work / "gaps.json").write_text(json.dumps({"gaps": gaps}), encoding="utf-8")

    os.chown(work, 1000, 1000)
    guard(base, work, "gap-of-file", "/input/gaps.json", file, "/input")
    if (work / "gap.id").read_text().strip() != gap_id:
        raise ValueError("Bundle file does not match its registered gap ID")
    if hashlib.sha256((work / "statement.txt").read_bytes()).hexdigest() != expected_statement:
        raise ValueError("Bundle statement hash differs from registered lease")

    (work / "pr.module").write_text(module + "\n", encoding="utf-8")
    (work / "task.kind").write_text(kind, encoding="utf-8")
    (work / "proof.lean").write_bytes(proof_bytes)

    kproof_src = bundle_dir / "proof.kproof"
    if expected_kproof:
        if not kproof_src.is_file() or kproof_src.is_symlink():
            raise ValueError("Missing uploaded kproof artifact")
        with kproof_src.open("rb") as stream:
            actual_kproof = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual_kproof != expected_kproof:
            raise ValueError("Uploaded kproof hash differs from registered ticket")
        try:
            os.link(kproof_src, work / "proof.kproof")
        except OSError:
            import shutil
            shutil.copyfile(kproof_src, work / "proof.kproof")
        os.chmod(work / "proof.kproof", 0o644)

    allow_verified_imports(base, work)
    guard(base, work, "imports", "/input/proof.lean", "/input/imports.json", "/input/build-imports.json")
    check_grh_imports(json.loads((work / "build-imports.json").read_text(encoding="utf-8")))
    guard(base, work, "closure", "/base", "/input/build-imports.json", file, "/input")
    check_grh_imports((work / "base-imports.txt").read_text(encoding="utf-8").splitlines())
    return file


def report_guard_result(result):
    if result.returncode == 1:
        refusal = next((line for line in result.stdout.splitlines() if line.startswith("REFUSED: ")), "")
        if refusal:
            # Keep the proof guard's diagnostic out of subprocess tracebacks and Markdown.
            raise ProofRefused("".join(c if c.isprintable() else " " for c in refusal[9:])[:1000])
    if result.stdout:
        print(result.stdout, end="", flush=True)
    result.check_returncode()
