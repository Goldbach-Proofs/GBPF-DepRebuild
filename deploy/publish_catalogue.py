"""Publish catalogue PRs merged by authorized maintainers after exact-commit CI."""
import argparse
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO = "CGandGameEngineLearner/goldbach-proofs"
OWNER_ID = 103875245
STORE = Path("/opt/goldbach-catalogues")
COLORS = {"blue": 8443, "green": 8444}
STATE = Path(os.environ.get("GOLDBACH_CANARY_STATE", "/etc/goldbach-canary/state"))
LOCK = os.environ.get("GOLDBACH_CANARY_LOCK", "/opt/goldbach-catalogues/canary.lock")
HEALTH_HOST = "www.movan.tech"
CURRENT = STORE / "current"
FILES = ("gaps.json", "problems.json")
MISSING = object()


def app_dir(color):
    return Path(f"/opt/goldbach-web-{color}")


def unit(color):
    return f"goldbach-web@{color}"


def read_state():
    """Return the primary instance, the canary instance and the canary share of read traffic."""
    try:
        values = dict(line.split("=", 1) for line in STATE.read_text(encoding="ascii").splitlines() if "=" in line)
        primary, canary, weight = values["PRIMARY"], values["CANARY"], int(values["WEIGHT"])
    except (OSError, ValueError, KeyError) as error:
        raise RuntimeError(f"Cannot read {STATE} ({error}); pass --color to choose the instance explicitly") from None
    if primary not in COLORS or canary not in COLORS or primary == canary:
        raise RuntimeError(f"{STATE} does not name two instances")
    return primary, canary, weight


def require_no_canary():
    """Both instances read the catalogue at startup, so a switch during a canary would split them."""
    try:
        _, _, weight = read_state()
    except RuntimeError:
        return
    if weight != 0:
        raise SystemExit("A canary release is in progress; finish it with canary.sh promote or rollback first")


def require_state():
    try:
        read_state()
    except RuntimeError as error:
        raise SystemExit(f"{error}; run canary.sh init first") from None


def require_single_instance(color):
    """Every instance reads the catalogue at startup, so only one may be running during a switch."""
    other = "green" if color == "blue" else "blue"
    try:
        shown = subprocess.run(["systemctl", "show", "-p", "LoadState,ActiveState", "--value", unit(other)],
                               capture_output=True, text=True, timeout=30).stdout.split()
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"cannot check {unit(other)}: {error}") from None
    if len(shown) == 2 and (shown[0] == "not-found" or shown[1] in ("inactive", "failed")):
        return
    raise SystemExit(f"{unit(other)} is not stopped (state {' '.join(shown) or 'unknown'}); "
                     "a catalogue release needs it stopped first")


def git(*args):
    return subprocess.check_output(["git", "--git-dir", str(STORE / "git"), *args], timeout=240)


def api(path):
    request = Request("https://api.github.com/repos/" + REPO + path,
                      headers={"Accept": "application/vnd.github+json"})
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if credentials:
        token = Path(credentials) / "github-token"
        if token.is_file():
            request.add_unredirected_header("Authorization", f"Bearer {token.read_text().strip()}")
    with urlopen(request, timeout=15) as reply:
        return json.load(reply)


def select(directory):
    link = STORE / "next"
    link.unlink(missing_ok=True)
    link.symlink_to(directory)
    link.replace(CURRENT)


def finish(stage, sha):
    destination = STORE / sha
    (stage / "revision").write_text(sha)
    stage.chmod(0o755)
    if destination.exists():
        # A crash before activation can leave a fully prepared version.
        if any((stage / f).read_bytes() != (destination / f).read_bytes() for f in FILES):
            raise RuntimeError("Staged catalogue differs from prepared version")
    else:
        stage.rename(destination)
    return destination


class InstanceConnection(HTTPSConnection):
    """Reach one instance on loopback while still verifying its www.movan.tech certificate."""

    def __init__(self, port, timeout=4):
        super().__init__(HEALTH_HOST, port, timeout=timeout, context=ssl.create_default_context())
        self.loopback = ("127.0.0.1", port)

    def connect(self):
        self.sock = socket.create_connection(self.loopback, self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def instance_health(color):
    with closing(InstanceConnection(COLORS[color])) as connection:
        connection.request("GET", "/health", headers={"Host": HEALTH_HOST, "Connection": "close"})
        return json.load(connection.getresponse())


def rendered(sha, color):
    """Confirm the revision on the instance, and publicly while it serves every request."""
    try:
        if instance_health(color).get("catalogue_revision") != sha:
            return False
    except (OSError, ValueError, HTTPException):
        return False
    try:
        primary, _, weight = read_state()
    except RuntimeError as error:
        print(f"Warning: skipping the public health check: {error}", file=sys.stderr, flush=True)
        return True
    if primary != color or weight != 0:
        return True
    try:
        with urlopen("https://www.goldbach.tech/health", timeout=6) as reply:
            return json.load(reply).get("catalogue_revision") == sha
    except (ValueError, OSError, HTTPException):
        return False


def reload_revision(sha, color):
    subprocess.run(["flock", "-w", "900", LOCK, "systemctl", "restart", unit(color)], check=True, timeout=1800)
    deadline = time.monotonic() + 300
    while time.monotonic() + 30 < deadline:
        if rendered(sha, color):
            return
        time.sleep(1)
    raise RuntimeError(f"{unit(color)} did not confirm revision " + sha)


def circleci_api(path):
    request = Request("https://circleci.com/api/v2/" + path, headers={"Accept": "application/json"})
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def circleci_release(sha):
    # A success on a contributor branch or a different revision cannot authorize publication.
    project = "gh/" + REPO
    source = "https://github.com/" + REPO
    pipelines = circleci_api(f"project/{project}/pipeline?branch=main")["items"]
    for pipeline in pipelines:
        vcs = pipeline.get("vcs", {})
        if (pipeline.get("project_slug") != project or vcs.get("branch") != "main"
                or vcs.get("revision") != sha or vcs.get("target_repository_url") != source):
            continue
        for workflow in circleci_api(f"pipeline/{pipeline['id']}/workflow")["items"]:
            if workflow["name"] != "catalogue-pilot" or workflow["status"] != "success":
                continue
            jobs = circleci_api(f"workflow/{workflow['id']}/job")["items"]
            if any(job["name"] == "lean-catalogue" and job["status"] == "success" for job in jobs):
                return {"id": int(pipeline["number"]), "provider": "circleci"}
    return None


AUTOMATION_BRANCH = "automation/proof-imports-"
AUTOMATION_MERGER_ID = int(os.environ.get("GOLDBACH_CATALOGUE_AUTOMATION_ID", "361439678"))


def automation_merge(detail):
    """Accept the import registrar merging its own mechanically verified registration PR.

    The registrar only ever adds module names to `imports` arrays, refuses to build a pull
    request that would change any other field, and requires every registered module to
    match main byte for byte. Every other catalogue pull request still needs an authorized
    research task publisher.
    """
    return ((detail.get("merged_by") or {}).get("id") == AUTOMATION_MERGER_ID
            and (detail.get("head") or {}).get("ref", "").startswith(AUTOMATION_BRANCH))


def approved(sha):
    prs = api("/commits/" + sha + "/pulls")
    pr = next((p for p in prs if p["merge_commit_sha"] == sha and p["base"]["ref"] == "main"
               and p["base"]["repo"]["full_name"] == REPO and p.get("merged_at")), None)
    if not pr:
        raise RuntimeError("Expected a merged catalogue PR for " + sha)
    detail = api("/pulls/" + str(pr["number"]))
    allowed = {OWNER_ID, *(int(uid) for uid in os.environ.get("GOLDBACH_CATALOGUE_MERGER_IDS", "").split())}
    if (detail.get("merged_by") or {}).get("id") not in allowed and not automation_merge(detail):
        raise RuntimeError("Catalogue PR requires an authorized research task publisher")
    if os.environ.get("GOLDBACH_CATALOGUE_CI") == "circleci":
        run = circleci_release(sha)
        return (detail, run) if run else None
    if os.environ.get("GOLDBACH_CATALOGUE_CI") == "jenkins":
        run = jenkins_release(sha)
        return (detail, {"id": run["id"], "provider": "jenkins"}) if run else None
    runs = api("/actions/workflows/catalogue.yml/runs?event=push&branch=main&head_sha=" + sha)["workflow_runs"]
    return next(((detail, r) for r in runs if r["head_sha"] == sha and r["conclusion"] == "success"), None)


def jenkins_release(sha):
    name = "Goldbach CI / catalogue release"
    query = urlencode({"check_name": name, "app_id": 5932842, "per_page": 100})
    runs = api(f"/commits/{sha}/check-runs?{query}")["check_runs"]
    return next((run for run in runs
                 if run.get("head_sha") == sha
                 and run.get("name") == name
                 and (run.get("app") or {}).get("id") == 5932842
                 and run.get("external_id") == f"main:catalogue:{sha}"
                 and run.get("status") == "completed"
                 and run.get("conclusion") == "success"), None)


def merge_catalogue(base, live, candidate, path):
    if live == base or live == candidate:
        return candidate
    if candidate == base:
        return live
    values = (base, live, candidate)
    if all(isinstance(value, dict) for value in values):
        merged = {}
        for key in dict.fromkeys((*candidate, *live, *base)):
            value = merge_catalogue(base.get(key, MISSING), live.get(key, MISSING),
                                    candidate.get(key, MISSING), f"{path}.{key}")
            if value is not MISSING:
                merged[key] = value
        return merged
    if path.endswith((".gaps", ".tracks")) and all(isinstance(value, list) for value in values):
        indexed = []
        for records in values:
            by_id = {record["id"]: record for record in records}
            if len(by_id) != len(records):
                raise ValueError(f"Duplicate ID at {path}")
            indexed.append(by_id)
        return list(merge_catalogue(*indexed, path).values())
    raise ValueError(f"Conflicting catalogue changes at {path}")


def activate(sha, parent, pr, run, color):
    old = CURRENT.resolve(strict=True)
    with tempfile.TemporaryDirectory(dir=STORE) as tmp:
        stage = Path(tmp) / "release"
        stage.mkdir()
        for name in FILES:
            path = "research/" + name
            original, candidate = (git("show", rev + ":" + path) for rev in (parent, sha))
            live = (old / name).read_bytes()
            if candidate == original or candidate == live:
                result = live
            elif live == original:
                result = candidate
            else:
                merged = merge_catalogue(*(json.loads(data) for data in (original, live, candidate)), name)
                result = (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            json.loads(result)
            (stage / name).write_bytes(result)
        history = json.loads((old / "history.json").read_bytes())
        history.append(dict(sha=sha, pr=pr["number"], title=pr["title"], actor=pr["merged_by"]["login"],
                            run=run["id"], provider=run.get("provider", "github"), at=datetime.now(timezone.utc).isoformat(timespec="seconds")))
        (stage / "history.json").write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
        prepared = finish(stage, sha)
        (STORE / "pending").write_text(sha)
        require_single_instance(color)
        select(prepared)
    try:
        reload_revision(sha, color)
    except Exception:
        select(old)
        reload_revision(old.name, color)
        (STORE / "pending").unlink(missing_ok=True)
        raise
    (STORE / "pending").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", metavar="LIVE_BASE_SHA")
    parser.add_argument("--color", choices=sorted(COLORS),
                        help="instance to restart; defaults to the primary instance")
    args = parser.parse_args()
    if not args.bootstrap:
        require_state()
    try:
        color = args.color or read_state()[0]
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    require_no_canary()
    require_single_instance(color)
    STORE.mkdir(exist_ok=True)
    if not (STORE / "git").exists():
        subprocess.run(["git", "init", "--bare", STORE / "git"], check=True)
    git("-c", "http.version=HTTP/1.1", "-c", "protocol.version=0",
        "fetch", "--quiet", "https://github.com/" + REPO + ".git", "refs/heads/main")
    if args.bootstrap:
        sha = args.bootstrap
        if CURRENT.exists() or not re.fullmatch("[a-f0-9]{40}", sha):
            raise RuntimeError("Bootstrap requires a fresh store and a full baseline SHA")
        git("merge-base", "--is-ancestor", sha, "FETCH_HEAD")
        with tempfile.TemporaryDirectory(dir=STORE) as tmp:
            stage = Path(tmp) / "release"
            stage.mkdir()
            for name in FILES:
                shutil.copyfile(app_dir(color) / name, stage / name)
            (stage / "history.json").write_text("[]")
            select(finish(stage, sha))
        reload_revision(sha, color)
        return
    base = CURRENT.resolve(strict=True).name
    git("merge-base", "--is-ancestor", base, "FETCH_HEAD")
    if (STORE / "pending").exists():
        if not rendered(base, color):
            reload_revision(base, color)
        (STORE / "pending").unlink()
    for sha in git("rev-list", "--first-parent", "--reverse", base+"..FETCH_HEAD").decode().splitlines():
        parent = sha+"^1"
        if not git("diff", "--name-only", parent, sha, "--", "research/ROADMAP.md", *["research/"+f for f in FILES]).strip():
            continue
        authorization = approved(sha)
        if authorization is None:
            return
        activate(sha, parent, *authorization, color)


if __name__ == "__main__":
    main()
