"""Publish website PRs merged by authorized maintainers after CI verifies the exact commit."""
import argparse
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO = "CGandGameEngineLearner/goldbach-proofs"
OWNER_ID = 103875245
STORE = Path("/opt/goldbach-site-releases")
COLORS = {"blue": 8443, "green": 8444}
STATE = Path(os.environ.get("GOLDBACH_CANARY_STATE", "/etc/goldbach-canary/state"))
LOCK = os.environ.get("GOLDBACH_CANARY_LOCK", "/opt/goldbach-catalogues/canary.lock")
HEALTH_HOST = "www.movan.tech"
MARKER = ".site-revision"
HEALTH = ("https://www.goldbach.tech/health", "https://www.movan.tech/goldbach/health")
RUNTIME = re.compile(
    r"(?:[a-z][a-z0-9-]*\.(?:html|js|css|png|svg)|join(?:-zh)?\.txt|china-apnic\.txt|"
    r"model-aliases\.json|"
    r"(?:server|desk|reductions|presence|landau|github_identity|zhihu_oauth|sponsors|ban_actor|qr)\.py)"
)


def app_dir(color):
    return Path(f"/opt/goldbach-web-{color}")


def unit(color):
    return f"goldbach-web@{color}"


def checkpoint(color):
    return STORE / f"checkpoint-{color}"


def pending(color):
    return STORE / f"pending-{color}.json"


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
    """A release while read traffic is split would leave the two instances on different versions."""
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


def git(*args):
    # A fetch of a revision that carries the Migrated snapshot takes minutes; the unit allows five.
    return subprocess.check_output(["git", "--git-dir", str(STORE / "git"), *args], timeout=240)


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as staged:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def api(path):
    request = Request("https://api.github.com/repos/" + REPO + path,
                      headers={"Accept": "application/vnd.github+json"})
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if credentials:
        token = Path(credentials) / "github-token"
        if token.is_file():
            request.add_unredirected_header("Authorization", f"Bearer {token.read_text().strip()}")
    with urlopen(request, timeout=12) as reply:
        return json.load(reply)


def main_commit():
    sha = api("/git/ref/heads/main")["object"]["sha"]
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("GitHub did not identify the main commit")

    def has_commit(repository):
        result = subprocess.run(
            ["git", "--git-dir", str(repository), "cat-file", "-e", sha + "^{commit}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        )
        return result.returncode == 0

    repository = STORE / "git"
    if not has_commit(repository):
        catalogue = Path("/opt/goldbach-catalogues/git")
        if has_commit(catalogue):
            git("fetch", "--quiet", str(catalogue), sha)
        else:
            git("-c", "http.version=HTTP/1.1", "-c", "protocol.version=0",
                "fetch", "--quiet", "https://github.com/" + REPO + ".git", sha)
        git("cat-file", "-e", sha + "^{commit}")
    return sha


def verified(sha):
    prs = api(f"/commits/{sha}/pulls")
    pr = next((p for p in prs if p.get("merge_commit_sha") == sha
               and p["base"]["ref"] == "main" and p["base"]["repo"]["full_name"] == REPO
               and p.get("merged_at")), None)
    if pr is None:
        raise RuntimeError(f"Website changes at {sha} require a merged PR")
    detail = api(f'/pulls/{pr["number"]}')
    allowed = {OWNER_ID, *(int(uid) for uid in os.environ.get("GOLDBACH_SITE_RELEASE_MERGER_IDS", "").split())}
    if (detail.get("merged_by") or {}).get("id") not in allowed:
        raise RuntimeError(f'PR #{pr["number"]} requires an authorized website publisher')
    if os.environ.get("GOLDBACH_SITE_CI") == "jenkins":
        return jenkins_release(sha) is not None
    runs = api("/actions/workflows/site-release.yml/runs?event=push&branch=main&head_sha=" + sha)["workflow_runs"]
    return any(run["head_sha"] == sha and run["conclusion"] == "success" for run in runs)


def jenkins_release(sha):
    name = "Goldbach CI / site release"
    query = urlencode({"check_name": name, "app_id": 5932842, "per_page": 100})
    runs = api(f"/commits/{sha}/check-runs?{query}")["check_runs"]
    return next((run for run in runs
                 if run.get("head_sha") == sha
                 and run.get("name") == name
                 and (run.get("app") or {}).get("id") == 5932842
                 and run.get("external_id") == f"main:site:{sha}"
                 and run.get("status") == "completed"
                 and run.get("conclusion") == "success"), None)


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


def public_health(expected, color):
    """Confirm the public entry points only while they route every request to this instance."""
    if expected is None:
        return True
    try:
        primary, _, weight = read_state()
    except RuntimeError as error:
        print(f"Warning: skipping the public health check: {error}", file=sys.stderr, flush=True)
        return True
    if primary != color or weight != 0:
        return True
    for url in HEALTH:
        with urlopen(url, timeout=4) as response:
            health = json.load(response)
        if health.get("status") != "ok" or health.get("site_revision") != expected:
            return False
    return True


def restart(expected, color):
    subprocess.run(["flock", "-w", "900", LOCK, "systemctl", "restart", unit(color)], check=True, timeout=1800)
    last_error = "no health check attempted"
    deadline = time.monotonic() + 300
    while time.monotonic() + 30 < deadline:
        try:
            health = instance_health(color)
            if health.get("status") != "ok" or health.get("site_revision") != expected:
                last_error = f"{unit(color)} returned {health!r}"
            elif not public_health(expected, color):
                last_error = "a public entry point did not confirm the revision"
            else:
                return
        except (OSError, ValueError, HTTPException) as error:
            last_error = f"{type(error).__name__}: {error}"
        time.sleep(1)
    raise RuntimeError(f"Instance health did not confirm website revision {expected} ({last_error})")


def blob(commit, name):
    path = "deploy/" + name
    entry = git("ls-tree", commit, "--", path)
    if not entry:
        return None
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"Expected a regular Git file for {path}")
    return git("show", f"{commit}:{path}")


def restore(backup, files, color):
    app = app_dir(color)
    for name in files:
        old = backup / name
        target = app / name
        if old.exists():
            atomic(target, old.read_bytes())
        else:
            target.unlink(missing_ok=True)
    marker = backup / MARKER
    restart(marker.read_text().strip() if marker.exists() else None, color)


def activate(sha, files, color):
    app = app_dir(color)
    old = {}
    updates = {}
    for name in files:
        target = app / name
        if target.is_symlink():
            raise RuntimeError(f"Unexpected symlink at {name}")
        live = target.read_bytes() if target.exists() else None
        base, candidate = blob(sha + "^1", name), blob(sha, name)
        if live != base and live != candidate:
            raise RuntimeError(f"Live file differs from both Git versions: {name}")
        old[name] = live
        updates[name] = candidate
    marker = app / MARKER
    old[MARKER] = marker.read_bytes() if marker.exists() else None
    updates[MARKER] = (sha + "\n").encode()

    backup = Path(tempfile.mkdtemp(prefix=sha[:12] + "-", dir=STORE))
    for name, value in old.items():
        if value is not None:
            atomic(backup / name, value)
    atomic(pending(color), json.dumps({"sha": sha, "backup": str(backup), "files": list(old)}).encode())
    try:
        for name, value in updates.items():
            if value is None:
                (app / name).unlink(missing_ok=True)
            else:
                atomic(app / name, value)
        restart(sha, color)
        atomic(checkpoint(color), sha.encode())
    except Exception:
        restore(backup, old, color)
        pending(color).unlink()
        raise
    pending(color).unlink()
    print(f"Published website {sha} to {color}; rollback snapshot {backup}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", metavar="LIVE_BASE_SHA")
    parser.add_argument("--color", choices=sorted(COLORS),
                        help="instance to publish into; defaults to the primary instance")
    args = parser.parse_args()
    if not args.bootstrap:
        require_state()
    try:
        color = args.color or read_state()[0]
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    require_no_canary()
    if pending(color).exists():
        interrupted = json.loads(pending(color).read_bytes())
        if not checkpoint(color).exists() or checkpoint(color).read_text().strip() != interrupted["sha"]:
            restore(Path(interrupted["backup"]), interrupted["files"], color)
        pending(color).unlink()
    if not (STORE / "git").exists():
        subprocess.run(["git", "init", "--bare", str(STORE / "git")], check=True)
    head = main_commit()
    if args.bootstrap:
        if checkpoint(color).exists() or not re.fullmatch(r"[a-f0-9]{40}", args.bootstrap):
            parser.error("bootstrap requires a fresh instance checkpoint and a full baseline SHA")
        git("merge-base", "--is-ancestor", args.bootstrap, head)
        atomic(checkpoint(color), args.bootstrap.encode())
        print(f"Recorded website baseline {args.bootstrap} for {color}", flush=True)
        return
    baseline = checkpoint(color).read_text().strip()
    git("merge-base", "--is-ancestor", baseline, head)
    for sha in git("rev-list", "--first-parent", "--reverse", baseline + ".." + head).decode().splitlines():
        changed = git("diff", "--no-renames", "--name-only", "-z", sha + "^1", sha, "--", "deploy/").decode().split("\0")
        files = [p.removeprefix("deploy/") for p in changed if RUNTIME.fullmatch(p.removeprefix("deploy/"))]
        if not files:
            atomic(checkpoint(color), sha.encode())
        elif verified(sha):
            activate(sha, files, color)
        else:
            print(f"Waiting for successful website verification for {sha}", flush=True)
            return


if __name__ == "__main__":
    main()
