"""Merge registered, independently accepted one-file Lean proofs and publish their sources."""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from desk_verdict import report_published
import proof_siblings
from github_app import APP_ID, GitHubApp, INSTALLATION_ID, RateLimited
from github_revision import REPO, SHA, pull_request
from kernel_replay_cache import inherit_proof_generation
from proof_blob import MAX_PROOF_BYTES, proof_blob
from proof_git import MainMoved, ProofGit
from verdict_manifest import GRH_MODULE, GRH_SRC, MODULE, PROOF_MODULE, module_path

CONTENTS_WRITE = {"contents": "write", "pull_requests": "read", "checks": "write"}
TRUST_FILES = ("lean-toolchain", "lake-manifest.json", "lakefile.toml", "CheckLemma.lean")
BATCH = 16
CATALOGUES = ("research/gaps.json", "research/problems.json")
CATALOGUE_MIRROR = ".catalogue.git"
DESK_HEALTH = "https://www.movan.tech/goldbach/health"
ROOT = Path("/opt/goldbach-ci")


class SkipMerge(ValueError):
    """The registered revision is no longer eligible."""


def task(base, gap_id):
    research = base / "research"
    gaps = json.loads((research / "gaps.json").read_bytes())["gaps"]
    for problem in json.loads((research / "problems.json").read_bytes()).values():
        gaps.extend(problem["gaps"])
    matches = [gap for gap in gaps if gap["id"] == gap_id]
    if len(matches) != 1 or not PROOF_MODULE.fullmatch(matches[0]["module"]):
        raise SkipMerge("No current registered community proof file")
    return matches[0]


def metadata(app, path, revision):
    if not SHA.fullmatch(revision):
        raise ValueError("Expected a full GitHub revision")
    data = app.request("GET", f"{REPO}/contents/{path}?ref={revision}")
    if not isinstance(data, dict) or data.get("type") != "file" or data.get("path") != path:
        raise ValueError("Expected a plain GitHub file")
    return data


def git_blob(content):
    return hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()


def revision_tree(app, revision):
    if not SHA.fullmatch(revision):
        raise ValueError("Expected a full GitHub revision")
    commit = app.request("GET", f"{REPO}/git/commits/{revision}")
    tree_sha = commit["tree"]["sha"]
    if commit["sha"] != revision or not SHA.fullmatch(tree_sha):
        raise ValueError("GitHub returned a different merge base")
    tree = app.request("GET", f"{REPO}/git/trees/{tree_sha}?recursive=1")
    if tree["sha"] != tree_sha or tree["truncated"]:
        raise ValueError("GitHub did not return the complete main tree")
    return {entry["path"]: entry for entry in tree["tree"]}


def verify_dependency(tree, base, path, expected=None, additions=None):
    # A later PR can depend on a proof accepted earlier in this unpublished batch.
    if additions is not None and path in additions:
        content = additions[path]
    else:
        content = (base / path).read_bytes()
    if expected is not None and hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"Verified dependency changed in the Jenkins baseline: {path}")
    entry = tree.get(path, {})
    if (entry.get("type") != "blob" or entry.get("mode") != "100644"
            or entry.get("sha") != git_blob(content)):
        raise ValueError(f"Verified dependency or pinned Lean input changed on main: {path}")


def manifest_hashes(record, target):
    manifest = record["manifest"]
    hashes = {}
    for item in manifest["rests_on"] + manifest["defs"]:
        module = item["module"]
        digest = item["sha256"]
        if (not MODULE.fullmatch(module) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or hashes.setdefault(module, digest) != digest):
            raise ValueError("Invalid proof dependency manifest")
    if target not in hashes:
        raise ValueError("The verified manifest does not include the target theorem")
    return hashes


def current_head(pr, expected):
    return (pr["head"]["sha"] == expected
            and pr["base"]["ref"] == "main"
            and pr["base"]["repo"]["full_name"] == REPO.removeprefix("/repos/"))


def proven_content(app, path, revision, expected):
    entry = metadata(app, path, revision)
    content = proof_blob(app, entry["sha"], entry["size"])
    if hashlib.sha256(content).hexdigest() != expected:
        raise SkipMerge("The GitHub proof bytes differ from the official verdict")
    return content


def resolve_record_target(record, base):
    module = record.get("module", "")
    generated = re.fullmatch(r"Conjectures\.Cuts\.(Task|Cut|Refute)[0-9a-f]{24}", module)
    kind = record.get("kind", "prove")
    if generated:
        if generated[1] != {"prove": "Task", "cut": "Cut", "refute": "Refute"}.get(kind):
            raise SkipMerge("The verified task kind differs from its assigned module")
        gap = {"module": module, "file": "lean/" + module_path(module)}
    else:
        if kind != "prove":
            raise SkipMerge("Missing assigned module in the verdict")
        gap = task(base, record["lemma_id"])
    path = gap["file"]
    module = path.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
    if gap["module"] != module or path != "lean/" + module_path(module):
        raise SkipMerge("The task does not map to its registered module")
    return path, module


def publish_main_check(app, commit_sha, record):
    name = "Goldbach CI / formal Lean verdict"
    external_id = f"main:authoritative:{commit_sha}:{record['run_id']}"
    if app.permissions.get("checks") != "write":
        return None
    page = 1
    while True:
        query = urlencode({"check_name": name, "app_id": APP_ID, "filter": "all", "per_page": 100, "page": page})
        checks = app.request("GET", f"{REPO}/commits/{commit_sha}/check-runs?{query}")["check_runs"]
        for item in checks:
            if (item.get("external_id") == external_id
                    and item.get("head_sha") == commit_sha
                    and (item.get("app") or {}).get("id") == APP_ID):
                return item["id"]
        if len(checks) < 100:
            break
        page += 1
    created = app.request("POST", f"{REPO}/check-runs", {
        "name": name,
        "head_sha": commit_sha,
        "external_id": external_id,
        "status": "completed",
        "conclusion": "success",
        "output": {
            "title": name,
            "summary": f"Lean verdict for {record['lemma_id']}: ACCEPTED. Task desk run {record['run_id']}.",
        },
    })
    return created["id"]


class MainView:
    """main's revision and tree, reused across the merges of one drain.

    The next publication reloads the tree whenever main moves.
    """

    def __init__(self, app):
        self.app = app
        self.revision = None
        self.entries = None

    def resolve(self):
        revision = self.app.request("GET", f"{REPO}/git/ref/heads/main")["object"]["sha"]
        if revision != self.revision:
            entries = revision_tree(self.app, revision)
            self.revision, self.entries = revision, entries
        return self


@dataclass
class PrivateProof:
    path: str
    hashes: dict
    expected: str
    content: bytes | None
    author: str
    email: str
    message: str


def prepare_private(head, record, base, submissions_dir):
    if record["verdict"] != "ACCEPTED" or record.get("head_sha") != head or not SHA.fullmatch(head):
        raise SkipMerge("No official ACCEPTED verdict for this submission")
    path, module = resolve_record_target(record, base)
    hashes = manifest_hashes(record, module)
    expected = hashes.pop(module)
    if submissions_dir is None:
        raise ValueError("Missing submissions directory for private proof publication")
    folder = submissions_dir / head
    source, ticket = folder / "proof.lean", folder / "ticket.json"
    content = None
    identity = {}
    # A restart after publishing may see a bundle that has already been cleaned.
    if source.is_file() and not source.is_symlink() and ticket.is_file():
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() == expected:
            content = data
            identity = json.loads(ticket.read_bytes())
    author = identity.get("handle", "contributor")
    if not isinstance(author, str) or not author.strip() or re.search(r"[\x00-\x1f<>]", author):
        raise ValueError("Invalid contributor in private submission ticket")
    uid = identity.get("github_uid")
    email = f"{uid}+{author}@users.noreply.github.com" if uid else f"{author}@users.noreply.github.com"
    message = f"Verify {record['lemma_id']} ({module})\n\nTask desk run: {record['run_id']}\nContributor: @{author}\n"
    return PrivateProof(path, hashes, expected, content, author, email, message)


def module_repo_path(name):
    """Repository path of a trusted module.

    The GRH adaptation is built from its own source directory, so its modules live under that
    directory instead of `lean/<module path>`.
    """
    root = GRH_SRC if GRH_MODULE.fullmatch(name) else ""
    return "lean/" + (f"{root}/{module_path(name)}" if root else module_path(name))


def dependency_paths(hashes):
    return {**{"lean/" + name: None for name in TRUST_FILES},
            **{module_repo_path(name): digest for name, digest in hashes.items()}}


def build_private_batch(repo, app, work, base, dry_run):
    """Only return provisional outcomes once Git has accepted the whole chain."""
    parent = start = repo.fetch()
    paths = {p.path for _, p in work}
    for _, proof in work:
        paths.update(dependency_paths(proof.hashes))
    entries = repo.entries(start, paths)
    staged = {}
    results = {}
    for job_id, proof in work:
        path = proof.path
        try:
            for name, digest in dependency_paths(proof.hashes).items():
                verify_dependency(entries, base, name, digest)
            if path in staged:
                revision, _, content = staged[path]
                if hashlib.sha256(content).hexdigest() != proof.expected:
                    raise SkipMerge("Another verified source already occupies the proof path")
            elif path in entries:
                entry = entries[path]
                if entry["mode"] != "100644" or entry["type"] != "blob":
                    raise SkipMerge("The registered proof path is not a plain file")
                size = int(repo.git("cat-file", "-s", entry["sha"]).stdout)
                if not 1 <= size <= MAX_PROOF_BYTES:
                    raise SkipMerge("The existing file exceeds the accepted proof size")
                content = repo.git("cat-file", "blob", entry["sha"]).stdout
                if hashlib.sha256(content).hexdigest() != proof.expected:
                    raise SkipMerge("The registered proof path already exists on main")
                # The cache is shallow. Recover the original publication commit on replay.
                commits = app.request("GET", f"{REPO}/commits?sha={start}&path={path}&per_page=1")
                if not commits:
                    raise ValueError("Could not identify the published proof commit")
                revision = commits[0]["sha"]
                if metadata(app, path, revision)["sha"] != entry["sha"]:
                    raise ValueError("Could not identify the published proof commit")
            else:
                for parent_path in Path(path).parents:
                    entry = entries.get(str(parent_path))
                    if entry is not None and entry["type"] != "tree":
                        raise SkipMerge("The proof path has a non-directory ancestor on main")
                content = proof.content
                if content is None:
                    raise SkipMerge("Private bundle missing or different from the official verdict")
                revision = None
                if not dry_run:
                    revision = repo.append(parent, path, content, git_blob(content), proof.message,
                                           proof.author, proof.email)
                    parent = revision
                staged[path] = revision, path, content
            results[job_id] = (revision, path, content)
        except (SkipMerge, ValueError, HTTPError, URLError) as error:
            results[job_id] = error
    if parent != start:
        repo.push(parent)
    elif not dry_run and app.request("GET", f"{REPO}/git/ref/heads/main")["object"]["sha"] != start:
        raise MainMoved("main advanced while reconciling existing proof paths")
    return results


def private_batch(repo, app, work, base, dry_run):
    for attempt in range(2):
        try:
            return build_private_batch(repo, app, work, base, dry_run)
        except MainMoved:
            if attempt:
                raise


@dataclass
class PreparedPR:
    path: str
    hashes: dict
    content: bytes
    merged: str | None


def prepare_pr(app, number, head, record, base):
    if record["verdict"] != "ACCEPTED" or record["head_sha"] != head:
        raise SkipMerge("No official ACCEPTED verdict for this revision")
    path, module = resolve_record_target(record, base)
    hashes = manifest_hashes(record, module)
    expected = hashes.pop(module)
    pr = pull_request(app, number)
    if not current_head(pr, head):
        raise SkipMerge("The pull request head or target has changed")
    if pr["merged"]:
        commit = pr["merge_commit_sha"]
        return PreparedPR(path, hashes, proven_content(app, path, commit, expected), commit)
    if pr["state"] != "open":
        raise SkipMerge("The pull request was closed")
    if pr["draft"] or pr["mergeable"] is False:
        raise ValueError("The pull request is a draft or has a merge conflict")
    files = app.request("GET", f"{REPO}/pulls/{number}/files?per_page=2")
    if (pr["changed_files"] != 1 or len(files) != 1 or files[0]["filename"] != path
            or files[0]["status"] != "added"):
        # The files endpoint follows the live PR. A changed head requires a fresh read.
        if not current_head(pull_request(app, number), head):
            raise ValueError("The pull request changed during preflight")
        raise SkipMerge("The pull request must add only the registered Lean file")
    return PreparedPR(path, hashes, proven_content(app, path, head, expected), None)


def merge(app, number, head, record, base, *, dry_run=False, view=None, prepared=None, additions=None):
    prepared = prepared or prepare_pr(app, number, head, record, base)
    path, content = prepared.path, prepared.content
    view = (view or MainView(app)).resolve()
    if prepared.merged:
        entry = view.entries.get(path, {})
        if entry.get("mode") != "100644" or entry.get("sha") != git_blob(content):
            raise SkipMerge("The merged proof differs from main")
        for name, digest in dependency_paths(prepared.hashes).items():
            verify_dependency(view.entries, base, name, digest, additions)
        return prepared.merged, path, content
    # PR metadata and proof bytes can be prefetched. Check mutable main at publication.
    base_revision, tree = view.revision, view.entries
    if path in tree:
        raise SkipMerge("The registered proof path already exists on main")
    for name, digest in dependency_paths(prepared.hashes).items():
        verify_dependency(tree, base, name, digest, additions)
    if dry_run:
        return None, path, content

    latest = pull_request(app, number)
    if not current_head(latest, head) or latest["state"] != "open" or latest["draft"]:
        raise ValueError("The pull request changed before its merge")
    if app.request("GET", f"{REPO}/git/ref/heads/main")["object"]["sha"] != base_revision:
        raise ValueError("main advanced while verifying the merge base")
    result = app.request("PUT", f"{REPO}/pulls/{number}/merge",
                         {"sha": head, "merge_method": "squash"})
    if not result.get("merged") or not SHA.fullmatch(result.get("sha", "")):
        raise ValueError("GitHub did not merge the exact verified revision")
    if metadata(app, path, result["sha"])["sha"] != git_blob(content):
        raise ValueError("GitHub merge did not preserve the verified source")
    revision = result["sha"]
    commit = app.request("GET", f"{REPO}/git/commits/{revision}")
    if commit["sha"] != revision:
        raise ValueError("GitHub returned a different squash commit")
    if [parent["sha"] for parent in commit["parents"]] == [base_revision]:
        tree[path] = {"type": "blob", "mode": "100644", "sha": git_blob(content)}
    else:
        # GitHub may have picked up a concurrent push after our last main check.
        tree = revision_tree(app, revision)
        for name, digest in dependency_paths(prepared.hashes).items():
            verify_dependency(tree, base, name, digest, additions)
    view.revision, view.entries = revision, tree
    return revision, path, content


@contextmanager
def snapshot_for(store, base, revision, *, proof_only=False, catalogue_only=False):
    with tempfile.TemporaryDirectory(prefix="stage-", dir=store) as folder:
        snapshot = Path(folder) / "base"
        subprocess.run(["cp", "-al", base, snapshot], check=True, timeout=90)
        yield snapshot
        target = store / f"{revision}-{Path(folder).name}"
        if proof_only or catalogue_only:
            try:
                inherit_proof_generation(base, snapshot, target)
            except OSError as exc:
                if catalogue_only:
                    raise  # Retry on the next poll with the old catalogue still active.
                logging.warning("New snapshot will start with a cold kernel cache: %s", exc)
        link = Path(folder) / "current"
        link.symlink_to(target)
        snapshot.rename(target)
        try:
            os.replace(link, store / "current")
        except OSError:
            # Let TemporaryDirectory reclaim the unpublished copy if switching failed.
            target.rename(snapshot)
            raise


class ProofSnapshot:
    """Collect verified changes for a single atomic switch of the trusted baseline."""

    def __init__(self, base):
        self.base = base
        self.additions = {}
        self.verified = None
        self.revision = None

    def add(self, revision, path, content):
        if not SHA.fullmatch(revision or ""):
            raise ValueError("Expected the exact published Git revision")
        module = path.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
        if not PROOF_MODULE.fullmatch(module) or path != "lean/" + module_path(module):
            raise ValueError("Invalid verified module path")
        if path in self.additions:
            if self.additions[path] != content:
                raise ValueError("Conflicting verified sources for the same path")
            return
        for parent in Path(path).parents:
            directory = self.base / parent
            if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
                raise ValueError("Invalid parent directory for trusted proof")
        previous = self.base / path
        exists = previous.exists()
        if previous.is_symlink() or (exists and (not previous.is_file() or previous.read_bytes() != content)):
            raise ValueError("Refusing to overwrite an existing trusted proof")
        if self.verified is None:
            registry = self.base / "verified-imports.json"
            self.verified = json.loads(registry.read_bytes()) if registry.exists() else {}
        digest = hashlib.sha256(content).hexdigest()
        if exists and self.verified.get(module) == digest:
            return
        if not exists:
            self.additions[path] = content
        self.verified[module] = digest
        self.revision = revision

    def publish(self, store):
        if self.revision is None:
            return
        with snapshot_for(store, self.base, self.revision, proof_only=True) as snapshot:
            for path, content in self.additions.items():
                target = snapshot / path
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as source:
                    source.write(content)
            # Copied files are hard-linked to the active baseline. Replace both inodes.
            index = snapshot / "verified-imports.json"
            index.unlink(missing_ok=True)
            index.write_text(json.dumps(self.verified, sort_keys=True, indent=2) + "\n", encoding="ascii")
            marker = snapshot / "PROOF_MERGE_REVISION"
            marker.unlink(missing_ok=True)
            marker.write_text(self.revision + "\n", encoding="ascii")


def catalogue_sources(store, revision):
    """Read the pinned Lean inputs and catalogue files of a revision from a blobless git mirror.

    The repository archive carries the Migrated snapshot and costs about a gigabyte per
    revision, which regularly exceeds the time limit on the relay. A blobless mirror fetches
    the commit and then only the blobs this check reads.
    """
    mirror = store / CATALOGUE_MIRROR
    if not (mirror / "HEAD").exists():
        subprocess.run(["git", "init", "--quiet", "--bare", str(mirror)], check=True, timeout=60)
        for key, value in (("remote.origin.url", ProofGit.url),
                           ("remote.origin.promisor", "true"),
                           ("remote.origin.partialclonefilter", "blob:none")):
            subprocess.run(["git", "-C", str(mirror), "config", key, value], check=True, timeout=60)
    if subprocess.run(["git", "-C", str(mirror), "cat-file", "-e", f"{revision}^{{commit}}"],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode != 0:
        subprocess.run(["git", "-C", str(mirror), "fetch", "--quiet", "--no-tags", "--depth=1",
                        "--filter=blob:none", "origin", revision], check=True, timeout=600)
    subprocess.run(["git", "-C", str(mirror), "update-ref", "refs/catalogue/last", revision],
                   check=True, timeout=30)
    sources = {}
    for path in ["lean/" + name for name in TRUST_FILES] + list(CATALOGUES):
        result = subprocess.run(["git", "-C", str(mirror), "cat-file", "blob", f"{revision}:{path}"],
                                check=True, capture_output=True, timeout=600)
        sources[path] = result.stdout
    return sources


def sync_published_catalogue(app, store):
    with urlopen(DESK_HEALTH, timeout=10) as response:
        health = json.loads(response.read(4096))
    revision = health["catalogue_revision"]
    if health["status"] != "ok" or not SHA.fullmatch(revision or ""):
        raise ValueError("The task desk did not report a healthy catalogue revision")
    base = (store / "current").resolve(strict=True)
    marker = base / "CATALOGUE_REVISION"
    if marker.is_file() and marker.read_text().strip() == revision:
        return
    comparison = app.request("GET", f"{REPO}/compare/{revision}...main?per_page=1")
    if comparison["merge_base_commit"]["sha"] != revision:
        raise ValueError("The published catalogue is outside main history")
    checks = app.request("GET", f"{REPO}/commits/{revision}/check-runs?check_name=Goldbach+CI+%2F+catalogue+release")
    if not any(check["name"] == "Goldbach CI / catalogue release"
               and check["head_sha"] == revision and check["conclusion"] == "success"
               and check["app"]["id"] == APP_ID for check in checks["check_runs"]):
        raise ValueError("The published catalogue has no successful release check for its exact commit")
    sources = catalogue_sources(store, revision)
    with snapshot_for(store, base, revision, catalogue_only=True) as snapshot:
        for name in TRUST_FILES:
            if sources["lean/" + name] != (base / "lean" / name).read_bytes():
                raise ValueError(f"The published catalogue requires a new Lean baseline: {name}")
        for name in CATALOGUES:
            document = sources[name][:20 * 1024 * 1024]
            json.loads(document)
            destination = snapshot / name
            destination.unlink()
            destination.write_bytes(document)
        marker = snapshot / "CATALOGUE_REVISION"
        marker.unlink(missing_ok=True)
        marker.write_text(revision + "\n", encoding="ascii")
    logging.info("Published Jenkins catalogue from %s", revision)


def eligible(db, first_job_id, limit=BATCH):
    return db.execute("""SELECT j.id,j.pr,j.sha,o.payload,coalesce(m.attempts,0)
        FROM ci_jobs j JOIN desk_runs r ON r.job_id=j.id
        JOIN desk_outbox o ON o.run=r.run_id AND o.attempt=1
        JOIN jenkins_dispatches d ON d.job_id=j.id AND d.result='SUCCESS'
        LEFT JOIN proof_merges m ON m.job_id=j.id
        WHERE j.kind='authoritative' AND j.pr>=0 AND j.id>=? AND o.delivered=1
          AND json_extract(o.payload,'$.verdict')='ACCEPTED'
          AND (m.job_id IS NULL OR (m.state='retry' AND m.retry_at<=?))
        ORDER BY j.id LIMIT ?""", (first_job_id, int(time.time()), limit)).fetchall()


def eligible_assemblies(db, limit=BATCH):
    if limit <= 0 or not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='assembly_publications'"
    ).fetchone():
        return []
    return db.execute(
        """SELECT plan_hash, lemma_id, run_id, kind, target_module, path, source,
                  manifest, contributors, attempts
           FROM assembly_publications
           WHERE state='pending' OR (state='retry' AND retry_at<=?)
           ORDER BY rowid LIMIT ?""",
        (int(time.time()), limit),
    ).fetchall()


RETRY_ERRORS = (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError)


@dataclass
class Job:
    id: int | str
    pr: int
    head: str
    record: dict
    attempts: int
    assembled: bool = False
    plan_hash: str | None = None


def prepare_assembly_job(row):
    plan_hash, lemma_id, run_id, kind, target_module, path, source, manifest_raw, contribs_raw, attempts = row
    content = bytes(source) if not isinstance(source, bytes) else source
    if not PROOF_MODULE.fullmatch(target_module) or path != "lean/" + module_path(target_module):
        raise SkipMerge("Invalid assembled target module path")
    manifest = json.loads(manifest_raw)
    record = {
        "lemma_id": lemma_id,
        "kind": "prove",
        "assembly_kind": kind,
        "module": target_module,
        "verdict": "ACCEPTED",
        "run_id": run_id,
        "manifest": manifest,
    }
    hashes = manifest_hashes(record, target_module)
    expected = hashes.pop(target_module)
    if hashlib.sha256(content).hexdigest() != expected:
        raise SkipMerge("Assembled source digest differs from verified manifest")
    raw_handles = [
        h for h in json.loads(contribs_raw or "[]")
        if isinstance(h, str) and h.strip() and not re.search(r"[\x00-\x1f<>]", h)
    ]
    credit = f"\nContributors: {', '.join('@' + h for h in raw_handles)}" if raw_handles else ""
    message = (
        f"Assemble {lemma_id} ({target_module})\n\n"
        f"Task desk assembly run: {run_id} ({kind}){credit}\n"
    )
    job = Job(
        id=f"assembly:{plan_hash}",
        pr=0,
        head=plan_hash[:40],
        record=record,
        attempts=attempts,
        assembled=True,
        plan_hash=plan_hash,
    )
    proof = PrivateProof(
        path=path,
        hashes=hashes,
        expected=expected,
        content=content,
        author="Goldbach CI",
        email="goldbach-ci@users.noreply.github.com",
        message=message,
    )
    return job, proof


def preflight(job, app, base, submissions_dir):
    try:
        if job.pr:
            return prepare_pr(app, job.pr, job.head, job.record, base)
        return prepare_private(job.head, job.record, base, submissions_dir)
    except RETRY_ERRORS as error:
        return error


def drain(db, app, store, first_job_id, *, dry_run=False, submissions_dir=None, desk_url=None, desk_secret=None):
    if not dry_run:
        proof_siblings.initialize(db)
    db.execute("""CREATE TABLE IF NOT EXISTS proof_merges (
        job_id INTEGER PRIMARY KEY, state TEXT NOT NULL, revision TEXT,
        attempts INTEGER NOT NULL, retry_at INTEGER NOT NULL)""")
    jobs = [Job(job_id, pr, head, json.loads(payload), attempts)
            for job_id, pr, head, payload, attempts in eligible(db, first_job_id)]
    asm_rows = eligible_assemblies(db, max(0, BATCH - len(jobs)))
    if not jobs and not asm_rows:
        return
    base = (store / "current").resolve(strict=True)
    prepared = {}
    if jobs:
        with ThreadPoolExecutor(max_workers=BATCH) as pool:
            futures = [pool.submit(preflight, job, app, base, submissions_dir) for job in jobs]
            prepared.update({job.id: future.result() for job, future in zip(jobs, futures)})
    for row in asm_rows:
        try:
            asm_job, asm_proof = prepare_assembly_job(row)
        except RETRY_ERRORS as error:
            plan_hash, lemma_id, run_id, _, _, _, _, _, _, attempts = row
            asm_job = Job(
                id=f"assembly:{plan_hash}", pr=0, head=plan_hash[:40],
                record={"lemma_id": lemma_id, "run_id": run_id, "kind": "prove"},
                attempts=attempts, assembled=True, plan_hash=plan_hash,
            )
            prepared[asm_job.id] = error
        else:
            prepared[asm_job.id] = asm_proof
        jobs.append(asm_job)

    # Only move uploads ahead of unrelated PRs. At a colliding path or a dependency
    # on an earlier PR, finish this prefix and pick up the rest in the next batch.
    pr_paths = set()
    uploads = []
    for index, job in enumerate(jobs):
        item = prepared[job.id]
        if isinstance(item, PreparedPR):
            pr_paths.add(item.path)
        elif isinstance(item, PrivateProof):
            if item.path in pr_paths or pr_paths.intersection(dependency_paths(item.hashes)):
                jobs = jobs[:index]
                break
            uploads.append((job.id, item))
    if uploads:
        try:
            with tempfile.TemporaryDirectory(prefix="proof-index-") as temp:
                cache = (Path(temp) if dry_run else store) / ".publication.git"
                repo = ProofGit(cache, Path(temp) / "index", app)
                prepared.update(private_batch(repo, app, uploads, base, dry_run))
        except RETRY_ERRORS as error:
            # A push may have succeeded even if the response was lost. Keep all bundles.
            prepared.update((job_id, error) for job_id, _ in uploads)

    view = MainView(app)
    snapshot = ProofSnapshot(base)
    ready = []
    cooldown = None
    for job in jobs:
        revision = None
        try:
            result = prepared[job.id]
            if isinstance(result, Exception):
                raise result
            if job.pr:
                result = merge(app, job.pr, job.head, job.record, base, dry_run=dry_run, view=view, prepared=result,
                               additions=snapshot.additions)
            revision, path, content = result
            if dry_run:
                print(f"Verified {job.pr or job.head} for publication: {path}", flush=True)
                continue
            snapshot.add(revision, path, content)
            ready.append((job, result))
        except RateLimited as error:
            cooldown = error
            break
        except RETRY_ERRORS as error:
            if not dry_run:
                record_result(db, job, submissions_dir, revision, error=error)

    # No successful receipt, sibling cleanup or bundle removal precedes the switch.
    try:
        snapshot.publish(store)
    except RETRY_ERRORS as error:
        for job, (revision, _, _) in ready:
            record_result(db, job, submissions_dir, revision, error=error)
        if cooldown:
            raise cooldown
        return

    for job, (revision, path, content) in ready:
        if not job.pr:
            if cooldown:
                continue  # Recover the published commit and finish the receipt after the cooldown.
            try:
                check_id = publish_main_check(app, revision, job.record)
                if desk_url and desk_secret:
                    report_published(
                        desk_url, desk_secret,
                        run_id=job.record["run_id"],
                        gap=job.record["lemma_id"],
                        commit_sha=revision,
                        check_id=check_id,
                        **({"assembled": True} if job.assembled else {}),
                    )
            except RateLimited as error:
                cooldown = error
                continue
            except RETRY_ERRORS as error:
                record_result(db, job, submissions_dir, revision, error=error)
                continue
        record_result(db, job, submissions_dir, revision, path, content)
    if cooldown:
        raise cooldown


def record_result(db, job, submissions_dir, revision, path=None, content=None, *, error=None):
    retry_at = 0
    if error is None:
        state = "merged"
        kind_label = "Assembly" if job.assembled else ("PR" if job.pr else "Private submission")
        logging.info("%s %s proof source published at %s", kind_label, job.pr or job.head, revision)
    elif isinstance(error, SkipMerge):
        state = "skipped"
        logging.info("Submission %s: %s", job.pr or job.head, error)
    else:
        state = "retry"
        retry_at = int(time.time()) + min(3600, 60 * 2 ** min(6, job.attempts))
        reason = f"HTTP {error.code}" if isinstance(error, HTTPError) else str(error)
        logging.warning("Submission %s: %s", job.pr or job.head, reason)
    with db:
        if job.assembled:
            db.execute(
                """UPDATE assembly_publications
                   SET state=?, revision=?, attempts=?, retry_at=?
                   WHERE plan_hash=?""",
                (state, revision, job.attempts + 1, retry_at, job.plan_hash),
            )
            sibling_job_id = -(1 + (int(job.plan_hash[:12], 16) % (1 << 48)))
        else:
            db.execute("INSERT OR REPLACE INTO proof_merges VALUES (?,?,?,?,?)",
                       (job.id, state, revision, job.attempts + 1, retry_at))
            sibling_job_id = job.id
        if state == "merged" and job.record.get("kind", "prove") == "prove":
            proof_siblings.enqueue(db, sibling_job_id, proof_siblings.Publication(
                job.record["lemma_id"], job.record["run_id"], path, git_blob(content), revision))
    if (not job.pr and not job.assembled and state in ("merged", "skipped")
            and submissions_dir and SHA.fullmatch(job.head)):
        shutil.rmtree(submissions_dir / job.head, ignore_errors=True)


SNAPSHOT_NAME = re.compile(r"^[0-9a-f]{40}-stage-[A-Za-z0-9_-]+$")


def prune_snapshots(store, *, keep_recent=32, min_age_seconds=3 * 3600, max_delete=25, now=None):
    current_link = store / "current"
    if not current_link.exists():
        return 0
    active = current_link.resolve(strict=True)
    timestamp = time.time() if now is None else now
    snapshots = []
    for entry in store.iterdir():
        if not SNAPSHOT_NAME.fullmatch(entry.name) or entry.is_symlink():
            continue
        try:
            stat = entry.stat()
            if not entry.is_dir() or entry.resolve() == active:
                continue
        except OSError:
            continue
        snapshots.append((stat.st_mtime, entry))
    snapshots.sort(key=lambda item: item[0], reverse=True)
    expired = [entry for mtime, entry in snapshots[keep_recent:] if timestamp - mtime >= min_age_seconds]
    removed = 0
    for entry in reversed(expired):
        if removed >= max_delete:
            break
        try:
            shutil.rmtree(entry)
            removed += 1
        except OSError as error:
            logging.warning("Could not remove old proof snapshot %s: %s", entry.name, error)
    if removed:
        logging.info("Pruned %s expired proof snapshots from %s", removed, store)
    return removed


def run_batch(args):
    permissions = {"contents": "read", "pull_requests": "read"} if args.dry_run else CONTENTS_WRITE
    app = GitHubApp(args.private_key, permissions=permissions, request_interval=0.35, parallel_reads=True)
    if not args.dry_run:
        installation = app.app_request("GET", f"/app/installations/{INSTALLATION_ID}")
        if installation["permissions"].get("contents") != "write":
            logging.info("Waiting for GitHub installation Contents write approval")
            return
        if installation["permissions"].get("checks") != "write":
            app = GitHubApp(args.private_key, permissions={
                "contents": "write", "pull_requests": "read",
            }, request_interval=0.35, parallel_reads=True)
    submissions_dir = Path(os.environ.get(
        "GOLDBACH_SUBMISSIONS_DIR",
        str(args.database.resolve().with_name("submissions")),
    ))
    desk_url = os.environ.get("GOLDBACH_DESK_URL")
    desk_secret_file = os.environ.get("GOLDBACH_DESK_SECRET_FILE")
    desk_secret = Path(desk_secret_file).read_bytes().strip() if desk_secret_file else None
    with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=rw", uri=True, timeout=15)) as db:
        store = args.store.resolve(strict=True)
        if not args.dry_run:
            try:
                sync_published_catalogue(app, store)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                logging.warning("Catalogue sync deferred: %s", error)
        try:
            drain(
                db, app, store, args.first_job_id, dry_run=args.dry_run,
                submissions_dir=submissions_dir, desk_url=desk_url, desk_secret=desk_secret,
            )
        finally:
            if not args.dry_run:
                prune_snapshots(store)
        if not args.dry_run:
            from register_proof_imports import open_import_pr, pending_imports
            try:
                if pending_imports((store / "current").resolve(strict=True)):
                    if installation["permissions"].get("pull_requests") != "write":
                        logging.warning("Automatic import registration requires GitHub App Pull requests write")
                    else:
                        registrar = GitHubApp(args.private_key, permissions={
                            "contents": "write", "pull_requests": "write"
                        }, request_interval=0.35)
                        open_import_pr(registrar, store, ROOT, REPO, revision_tree, git_blob)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                logging.warning("Automatic import registration deferred: %s", error)
            if args.schedule_dir:
                return bool(eligible(db, args.first_job_id, limit=1) or eligible_assemblies(db, limit=1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--private-key", required=True)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--first-job-id", required=True, type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--schedule-dir", type=Path, help="Runtime directory shared with the systemd backlog trigger")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    schedule_dir = args.schedule_dir if not args.dry_run else None
    if schedule_dir:
        cooldown = schedule_dir / "cooldown"
        if cooldown.exists() and cooldown.stat().st_mtime > time.time():
            return
    try:
        if args.dry_run:
            more = run_batch(args)
        else:
            # Manual invocations and timer runs share the same Git cache, SQLite and current link.
            import fcntl
            with (args.store / ".publication.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                more = run_batch(args)
    except RateLimited as error:
        logging.info("GitHub requested a cooldown until %s", error.retry_at)
        if schedule_dir:
            cooldown.touch()
            os.utime(cooldown, (error.retry_at, error.retry_at))
        return
    if more and schedule_dir:
        (schedule_dir / "next").touch()


if __name__ == "__main__":
    main()
