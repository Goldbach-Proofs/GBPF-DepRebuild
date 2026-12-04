"""Persist checked reductions and their premises alongside a desk's lease ledger."""
import hashlib
import json
import os
import re
import time

MAX_DEPTH = 8
MAX_LIVE = 3
CREDIT_POINTS = 1
KINDS = ("prove", "cut", "refute")

# Claim policy for frozen cut IDs reviewed on the Joshi abc desk on 2026-11-30.
CUT_CLAIMS_CLOSED = frozenset({
    "L-joshi-abc-cut-000deb7cb0761ceb9375482d",
    "L-joshi-abc-cut-0119bae110d7953e0a45dd5d",
    "L-joshi-abc-cut-0309ca5f8596af58aa5cdb06",
    "L-joshi-abc-cut-054b06cc5fc92c4a444b27ae",
    "L-joshi-abc-cut-0930aede3b89b03e617e23c0",
    "L-joshi-abc-cut-0db92ec14225688a6e6fe976",
    "L-joshi-abc-cut-1042cf0a17d3aa3c18a486b6",
    "L-joshi-abc-cut-1391c322114c0bd1710d089c",
    "L-joshi-abc-cut-13c35d0048d24f50068ba08d",
    "L-joshi-abc-cut-1774e326716af39d3417e6d4",
    "L-joshi-abc-cut-1a4c18dc22328887bc9c78bf",
    "L-joshi-abc-cut-1d14596537e9f383969a3029",
    "L-joshi-abc-cut-1f98015fddb575abc952c8d9",
    "L-joshi-abc-cut-22aca58b4b8b6f8260a2f4ca",
    "L-joshi-abc-cut-238fd016fcb38e3a6fd1c9d2",
    "L-joshi-abc-cut-241780a29f83aaac4260f079",
    "L-joshi-abc-cut-2bd856333e81c62de486ecbc",
    "L-joshi-abc-cut-3020e22b6d90429dccad4031",
    "L-joshi-abc-cut-30ca6e419a33731c37190cdc",
    "L-joshi-abc-cut-330c171852d4fd872d856d81",
    "L-joshi-abc-cut-340e6130845035bb6e46e7c8",
    "L-joshi-abc-cut-3abfb54d1fb93f68beb5a9e9",
    "L-joshi-abc-cut-3d8d3d4fe15a63af0c68879d",
    "L-joshi-abc-cut-44efd205e8e8e9f4c4744bdb",
    "L-joshi-abc-cut-49faa55bf80534a895fb994b",
    "L-joshi-abc-cut-5085d0bdd92e092fc1b4ec87",
    "L-joshi-abc-cut-5405e30311923b578b80ddd2",
    "L-joshi-abc-cut-604568be0b93331b41141a24",
    "L-joshi-abc-cut-6096fcb20714bbb41d968d21",
    "L-joshi-abc-cut-6bedc25d7f46e072fa123415",
    "L-joshi-abc-cut-6e800d9b739c38560307e490",
    "L-joshi-abc-cut-6fe43c54f9d36ad674e6a517",
    "L-joshi-abc-cut-769c835ba6fae4b61eef6424",
    "L-joshi-abc-cut-771ba4f46a289f58e1830f29",
    "L-joshi-abc-cut-7809182994e9993747444a37",
    "L-joshi-abc-cut-7ccf0b0725b7e127ef34f6f1",
    "L-joshi-abc-cut-7fb11455e7f7e6876da2d0b5",
    "L-joshi-abc-cut-8276d91cf4975adb111708a7",
    "L-joshi-abc-cut-875718dd8472cab4909da73e",
    "L-joshi-abc-cut-8789e3aa32a1551f7735bb05",
    "L-joshi-abc-cut-889c9f028f662981f9fb3e94",
    "L-joshi-abc-cut-8a08f178596e1aa0b030d971",
    "L-joshi-abc-cut-8fdefced32d9779a19668beb",
    "L-joshi-abc-cut-925c3f99df009e7b9562a60e",
    "L-joshi-abc-cut-9a656cc17c3a54eee1b61b34",
    "L-joshi-abc-cut-9d07e82f5e239f6a53495893",
    "L-joshi-abc-cut-9d5994a6bc69e66dd642f887",
    "L-joshi-abc-cut-a143922cc39ea5a3e68f559d",
    "L-joshi-abc-cut-a76d672be34e5a32d886cd7d",
    "L-joshi-abc-cut-a957e558981f69e61a6181d7",
    "L-joshi-abc-cut-aaaedde0f185e690627b803f",
    "L-joshi-abc-cut-adee74b18f025ea394784643",
    "L-joshi-abc-cut-af135e86506dd48c16a24539",
    "L-joshi-abc-cut-b2bc176750c84efa9ff32d3c",
    "L-joshi-abc-cut-bb2aa50f020089d27e7b4241",
    "L-joshi-abc-cut-bb5cc6955719ced50a17b454",
    "L-joshi-abc-cut-bcf388ee0c915ed05bfd66fb",
    "L-joshi-abc-cut-be2be5589f66e55794ccf82e",
    "L-joshi-abc-cut-beb7c34802c2546292b66485",
    "L-joshi-abc-cut-c584c0ea2218871f68e6d898",
    "L-joshi-abc-cut-c932dbb6abcfe12c2f1db8e6",
    "L-joshi-abc-cut-c9781d1809f860fa769772cb",
    "L-joshi-abc-cut-c9a2c8a43d1f184cb8c6b8db",
    "L-joshi-abc-cut-d36b4834f1dc79f82e95eaed",
    "L-joshi-abc-cut-d7a37e9f56bc73855d817322",
    "L-joshi-abc-cut-da3d92c1ae14490e78fba400",
    "L-joshi-abc-cut-db582fd89aac09fc03a0cc3e",
    "L-joshi-abc-cut-deac2bcc2915eaef11b15360",
    "L-joshi-abc-cut-e4833dd4f76f721db80c361a",
    "L-joshi-abc-cut-e91f4e1792eeb07d827f4ddc",
    "L-joshi-abc-cut-eab1196975131c28d44971b3",
    "L-joshi-abc-cut-f049279414c9cb5bffb443a4",
})
CUT_CLAIMS_EXPLICIT = frozenset({
    "L-joshi-abc-cut-1c13cb89bb71afebf7e2d448",
    "L-joshi-abc-cut-1ee90a51fc18cb9f5c92b41a",
    "L-joshi-abc-cut-53a9700fed425748e86d8e29",
    "L-joshi-abc-cut-87890c34baaed310ce2ec1ae",
    "L-joshi-abc-cut-a3cd0d3baca0a0da13b5369d",
    "L-joshi-abc-cut-c2d73cbc39b95b209f6519d4",
    "L-joshi-abc-cut-d0bff8fa2edbe45f9123e0ae",
    "L-joshi-abc-cut-f8216742adb0811e8bde7419",
})


# Twin-prime cut IDs reviewed on 2026-11-30. Verified refutations use the lease ledger.
TWIN_PRIME_CUT_CLAIMS_CLOSED = frozenset({
    "L-twin-primes-cut-029dc6c701f6202cc93d64bc",
    "L-twin-primes-cut-03e91720abde4cbd18afb59d",
    "L-twin-primes-cut-082c3fd5d3c1653f53361b47",
    "L-twin-primes-cut-0ac19a29b59357ccca6b39a9",
    "L-twin-primes-cut-0db1316bfc5bd95d8e6ea19d",
    "L-twin-primes-cut-1301d59a2338d845e7539b4f",
    "L-twin-primes-cut-17b54f94162a053bfed54f96",
    "L-twin-primes-cut-2b5a8c39956bd7392fecdf97",
    "L-twin-primes-cut-32ca7cf14122961f17ddcc2c",
    "L-twin-primes-cut-354576e93b5236036019b93d",
    "L-twin-primes-cut-3a842ed87750a79c502724ed",
    "L-twin-primes-cut-4063accfc766c0ba8313da20",
    "L-twin-primes-cut-4781decae42fc1bb3d8a1347",
    "L-twin-primes-cut-479593ccd0bc3c6220f38bf8",
    "L-twin-primes-cut-490742402118018b9e1263c4",
    "L-twin-primes-cut-4a881f58d04032da6e615119",
    "L-twin-primes-cut-533a836737983dd3a3f13944",
    "L-twin-primes-cut-5822ea69d13f4e788663f848",
    "L-twin-primes-cut-5b97f5cb6a779574aff79a0d",
    "L-twin-primes-cut-5c5792a29777c38bb6cb6312",
    "L-twin-primes-cut-5f2dc39f2f9b3fcf3ca8223c",
    "L-twin-primes-cut-6dd78dd34f5b47932c6f95e8",
    "L-twin-primes-cut-6f59ff9d4cc40e3684142534",
    "L-twin-primes-cut-7125c6531b4d364492991c27",
    "L-twin-primes-cut-726d6ddd6d89b7dced2f331e",
    "L-twin-primes-cut-783605e9a69454bea51bd14d",
    "L-twin-primes-cut-7be44c68a133958f2679816c",
    "L-twin-primes-cut-7bf17ea9d111457e15273ea5",
    "L-twin-primes-cut-7cea2ea625643c0fbab91df7",
    "L-twin-primes-cut-7df6488493d0cbde5cd8f7d8",
    "L-twin-primes-cut-8f988f864aba235b65311837",
    "L-twin-primes-cut-9b7b0df0b283f626411c346a",
    "L-twin-primes-cut-9c9db9c2630a4c5cfe91d0a4",
    "L-twin-primes-cut-a089fe838304757829129362",
    "L-twin-primes-cut-a30dd9f4e458bcb344cc867c",
    "L-twin-primes-cut-a699accda629cb2ad4cb8c42",
    "L-twin-primes-cut-a902f1ab4cf028bbda164aaa",
    "L-twin-primes-cut-a96389a36c2089912ecb0d4a",
    "L-twin-primes-cut-ac088432ed2e1081fb555fa5",
    "L-twin-primes-cut-ad34825ee8aed303a7339e2d",
    "L-twin-primes-cut-ba7e312e469cd7df49728a03",
    "L-twin-primes-cut-bcd60bdfd03f9447ea5be6ee",
    "L-twin-primes-cut-bee021ebe889b4e86d33bd75",
    "L-twin-primes-cut-c28283b50da35ad955b86276",
    "L-twin-primes-cut-c4d970ad7e3b3e3682eb6127",
    "L-twin-primes-cut-c4f900e803b1ac4face86c85",
    "L-twin-primes-cut-ca49beb934da90f56c9fbdbc",
    "L-twin-primes-cut-ca7069c2d15a8469ca14dd11",
    "L-twin-primes-cut-ccb5f428e47d60f09711f5ce",
    "L-twin-primes-cut-d1c8bdcbbc23318d2fa140a6",
    "L-twin-primes-cut-d4d6b97fff3c03f212875fd6",
    "L-twin-primes-cut-d504bad253604ae5722abd38",
    "L-twin-primes-cut-d62442813665a200ab833730",
    "L-twin-primes-cut-ddab647a7e2aa9860a513fa1",
    "L-twin-primes-cut-e9c2ec4ffccbf0815ac96f25",
    "L-twin-primes-cut-eab152a8e7bb4b1e20729adb",
    "L-twin-primes-cut-eba5f837e6410094a92ad1bd",
    "L-twin-primes-cut-ec0fcc8e596b82a953459c43",
    "L-twin-primes-cut-ee49891a8c82ba48c17ab308",
    "L-twin-primes-cut-eedddc81d2d4dd82433344e1",
    "L-twin-primes-cut-f3a8b1d518207677f28758c3",
    "L-twin-primes-cut-f499154bfd96a23e21965c56",
    "L-twin-primes-cut-fef8f2b2d5faa98f1c4da89b",
    "L-twin-primes-cut-ff1a560653b66e80da5ba4f4",
})
TWIN_PRIME_CUT_CLAIMS_EXPLICIT = frozenset({
    "L-twin-primes-cut-3567d85768c92b3b8658392f",
    "L-twin-primes-cut-37f3e636d2e8eeb1ebf7d2d4",
    "L-twin-primes-cut-3d694079f6ca95a5f8df60d0",
})

def cuts_enabled():
    """New cuts are frozen unless the desk process sets GOLDBACH_CUTS_ENABLED=1."""
    return os.environ.get("GOLDBACH_CUTS_ENABLED") == "1"
GENERATED_ID = re.compile(r"L-([a-z]+(?:-[a-z]+)*)-cut-([0-9a-f]{24})")
SCHEMA = """
CREATE TABLE IF NOT EXISTS cut_tasks (
    id TEXT PRIMARY KEY, descriptor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reductions (
    run INTEGER PRIMARY KEY, parent TEXT NOT NULL, module TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT
);
CREATE INDEX IF NOT EXISTS reductions_by_parent ON reductions(parent, state);
CREATE TABLE IF NOT EXISTS cut_premises (
    run INTEGER NOT NULL, position INTEGER NOT NULL, child TEXT NOT NULL,
    PRIMARY KEY(run, position), UNIQUE(run, child)
);
CREATE INDEX IF NOT EXISTS cuts_using_child ON cut_premises(child);
CREATE TABLE IF NOT EXISTS assembled_proofs (
    gap TEXT PRIMARY KEY, run INTEGER NOT NULL, certificate TEXT NOT NULL
);
"""


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def target(gap, module):
    return {**gap, "module": module, "file": "lean/" + module.replace(".", "/") + ".lean"}


def cut_reason(gap, live, depth=0):
    if not cuts_enabled():
        return "cuts_closed"
    if max(gap.get("depth", 0), depth) >= MAX_DEPTH:
        return "cut_depth_limit"
    if live >= MAX_LIVE:
        return "cut_limit"
    return None


def live_depths(conn):
    """Return the longest incoming and outgoing live paths for each task."""
    incoming, outgoing = {}, {}
    for start, end, depth in conn.execute("""
        WITH RECURSIVE edges(parent, child) AS (
            SELECT r.parent, p.child FROM reductions r JOIN cut_premises p ON p.run=r.run
            WHERE r.state='live'
        ), paths(start, end, depth) AS (
            SELECT parent, child, 1 FROM edges
            UNION
            SELECT p.start, e.child, p.depth+1 FROM paths p
            JOIN edges e ON e.parent=p.end WHERE p.depth < ?
        )
        SELECT start, end, depth FROM paths
    """, (MAX_DEPTH + 1,)):
        incoming[end] = max(incoming.get(end, 0), depth)
        outgoing[start] = max(outgoing.get(start, 0), depth)
    return incoming, outgoing


def inactive_tasks(conn):
    """Dynamic tasks stay active while reachable through any live cut."""
    return {key for key, in conn.execute("""
        WITH RECURSIVE reachable(gap) AS (
            SELECT DISTINCT parent FROM reductions
            WHERE state='live' AND parent NOT IN (SELECT id FROM cut_tasks)
            UNION
            SELECT p.child FROM reachable a
            JOIN reductions r ON r.parent=a.gap AND r.state='live'
            JOIN cut_premises p ON p.run=r.run
        )
        SELECT id FROM cut_tasks WHERE id NOT IN (SELECT gap FROM reachable)
    """)}


def live_cut_children(conn):
    """Return {parent_id: [[child1, ...], ...]} for all live dynamic cuts."""
    by_run = {}
    parents = {}
    for run, parent, child in conn.execute("""
        SELECT r.run, r.parent, p.child
        FROM reductions r JOIN cut_premises p ON p.run = r.run
        WHERE r.state = 'live'
        ORDER BY r.run, p.position
    """):
        parents[run] = parent
        by_run.setdefault(run, []).append(child)
    grouped = {}
    for run, children in by_run.items():
        grouped.setdefault(parents[run], []).append(children)
    return grouped


def superseded_static_tasks(static_gaps, resolved_ids, *, global_gaps=None, global_dependents=None):
    """Identify unresolved auxiliary static lemmas ('role' == 'lemma') whose every
    non-conditional transitive downstream consumer is already resolved.

    Guardrails:
    - Never retires standalone 'target' or 'endpoint' conjectures (or untyped tasks).
    - Never treats a 'conditional' implication or an unresolved parent's 'bridge'
      as a terminal settled consumer; traversal continues to the unconditional target.
    """
    all_gaps = global_gaps if global_gaps is not None else static_gaps
    if global_dependents is not None:
        dependents = global_dependents
    else:
        dependents = {}
        for gid, gap in all_gaps.items():
            for dep in gap.get("depends_on", ()):
                dependents.setdefault(dep, []).append(gid)

    sr_parents_of = {}
    bridge_targets_of = {}
    for pid, pgap in all_gaps.items():
        for sr in pgap.get("static_reductions", ()):
            bridge = sr.get("bridge")
            if bridge:
                sr_parents_of.setdefault(bridge, set()).add(pid)
                bridge_targets_of.setdefault(bridge, set()).add(pid)
            for inp in sr.get("inputs", ()):
                sr_parents_of.setdefault(inp, set()).add(pid)

    superseded = set()
    for cid, cgap in static_gaps.items():
        if cid in resolved_ids or cgap.get("claims_closed") or cgap.get("role") != "lemma":
            continue
        direct = set(dependents.get(cid, ())) | sr_parents_of.get(cid, set())
        if not direct:
            continue
        queue = list(direct)
        visited = {cid}
        terminal_settled = 0
        still_needed = False
        while queue:
            u = queue.pop(0)
            if u in visited:
                continue
            visited.add(u)
            ugap = all_gaps.get(u)
            if ugap is None:
                still_needed = True
                break
            is_implication = ugap.get("role") == "conditional" or u in bridge_targets_of
            if is_implication:
                nxt = (set(dependents.get(u, ())) | bridge_targets_of.get(u, set())) - visited
                if not nxt:
                    still_needed = True
                    break
                queue.extend(nxt)
            else:
                if u not in resolved_ids:
                    still_needed = True
                    break
                terminal_settled += 1
        if not still_needed and terminal_settled > 0:
            superseded.add(cid)
    return superseded


def task_dispatch_metrics(
    gaps_by_id, resolved_ids, refuted_ids=frozenset(), live_cuts=None, *,
    global_gaps=None, global_dependents=None, superseded_ids=None,
):
    """Compute bottom-up DAG readiness and downstream unlock weights for task dispatch."""
    all_gaps = global_gaps if global_gaps is not None else gaps_by_id
    if global_dependents is not None:
        dependents = global_dependents
    else:
        dependents = {}
        for gid, gap in all_gaps.items():
            for dep in gap.get("depends_on", ()):
                dependents.setdefault(dep, []).append(gid)

    if superseded_ids is None:
        superseded_ids = superseded_static_tasks(
            all_gaps, resolved_ids, global_gaps=all_gaps, global_dependents=dependents,
        )

    parents_awaiting = set()
    premise_best = {}
    extra_dependents = {}

    def _register_reduction(pid, c_list):
        total = len(c_list)
        if not total:
            return
        done = sum(1 for c in c_list if c in resolved_ids)
        score = (1000 if done == total - 1 else 100) + (100 * done) // total
        prog = f"{done}/{total}"
        for c in c_list:
            extra_dependents.setdefault(c, set()).add(pid)
            if c not in resolved_ids:
                prev = premise_best.get(c)
                if prev is None or score > prev[0]:
                    premise_best[c] = (score, prog)

    for pid, cut_lists in (live_cuts or {}).items():
        pgap = all_gaps.get(pid, {})
        if pid in resolved_ids or pid in refuted_ids or pgap.get("refutation"):
            continue
        valid = [
            c_list for c_list in cut_lists
            if c_list and not any(c in refuted_ids or all_gaps.get(c, {}).get("refutation") for c in c_list)
        ]
        if valid:
            parents_awaiting.add(pid)
            for c_list in valid:
                _register_reduction(pid, c_list)

    for pid, pgap in all_gaps.items():
        if pid in resolved_ids or pid in refuted_ids or pgap.get("refutation"):
            continue
        for sr in pgap.get("static_reductions", ()):
            inputs = sr.get("inputs", ())
            bridge = sr.get("bridge")
            if not inputs or not bridge:
                continue
            c_list = [*inputs, bridge]
            if any(c in refuted_ids or all_gaps.get(c, {}).get("refutation") for c in c_list):
                continue
            parents_awaiting.add(pid)
            _register_reduction(pid, c_list)

    metrics = {}
    for gid, gap in gaps_by_id.items():
        unproved_deps = [d for d in gap.get("depends_on", ()) if d not in resolved_ids]
        awaiting = gid in parents_awaiting
        if awaiting:
            readiness, tier = "awaiting_premises", 2
        elif unproved_deps:
            readiness, tier = "deps_incomplete", 1
        else:
            readiness, tier = "ready", 0
        best_score, best_prog = premise_best.get(gid, (0, None))
        raw_deps = set(dependents.get(gid, ())) | extra_dependents.get(gid, set())
        blocking_count = sum(
            1 for v in raw_deps
            if v not in resolved_ids and v not in refuted_ids and v not in superseded_ids
            and not all_gaps.get(v, {}).get("refutation")
        )
        metrics[gid] = {
            "readiness": readiness,
            "tier": tier,
            "unproved_deps": unproved_deps,
            "awaiting_premises": awaiting,
            "near_assembly_score": best_score,
            "reduction_progress": best_prog,
            "blocking_count": blocking_count,
        }
    return metrics


def cut_descriptor(data):
    gap = {**json.loads(data), "parallel": True}
    # This persisted cut copied the old module name from its parent before the namespace migration.
    if (gap["id"] == "L-goldbach-cut-2227bc30cdcedfaeb5f95979"
            and gap.get("imports") == ["PEqualNP.Outside.L_goldbach_skirt_paired_annulus_kernel"]):
        gap["imports"] = ["Conjectures.Goldbach.SkirtPairedAnnulusKernel"]
    if gap["id"] in CUT_CLAIMS_CLOSED or gap["id"] in TWIN_PRIME_CUT_CLAIMS_CLOSED:
        gap["claims_closed"] = True
    elif gap["id"] in CUT_CLAIMS_EXPLICIT or gap["id"] in TWIN_PRIME_CUT_CLAIMS_EXPLICIT:
        gap["challenge_only"] = True
    return gap


def catalogue(conn, static):
    return {**static, **{key: cut_descriptor(data) for key, data in conn.execute(
        "SELECT id,descriptor FROM cut_tasks")}}


def validate_children(children):
    if (not isinstance(children, list) or not 2 <= len(children) <= 4
            or any(not isinstance(s, str) or not s.strip() or len(s) > 2000 for s in children)
            or len(set(children)) != len(children)):
        raise ValueError("Invalid kernel reduction premises")


def register(conn, parent, lease, children, gaps, slug, refuted, proved, descriptions=None):
    validate_children(children)
    run = lease["run_id"]
    if conn.execute("SELECT 1 FROM reductions WHERE run=?", (run,)).fetchone():
        return
    live = conn.execute("SELECT count(*) FROM reductions WHERE parent=? AND state='live'",
                        (parent["id"],)).fetchone()[0]
    incoming, outgoing = live_depths(conn)
    parent_depth = max(parent.get("depth", 0), incoming.get(parent["id"], 0))
    reason = ("settled" if parent["id"] in proved or parent["id"] in refuted or parent.get("refutation")
              else cut_reason(parent, live, parent_depth))
    if parent["id"] in inactive_tasks(conn):
        reason = "cut_inactive"
    by_statement = {g["statement"]: g for g in gaps.values()}
    # Keep the checked implication, but do not issue another numerical instance.
    def numeric_pattern(statement):
        tokens = re.findall(r"\w+|[^\w\s]", statement)
        return tuple(None if t.isascii() and t.isdecimal() else t for t in tokens)

    new_patterns = {numeric_pattern(s) for s in children if s not in by_statement}
    new_patterns = {p for p in new_patterns if None in p}
    if not reason and new_patterns:
        seen = set()
        for statement in dict.fromkeys([*children, *by_statement]):
            pattern = numeric_pattern(statement)
            if pattern in new_patterns:
                if pattern in seen:
                    reason = "numeric_instance_series"
                    break
                seen.add(pattern)

    forbidden = {key for key, in conn.execute("""
        WITH RECURSIVE ancestors(gap) AS (
          SELECT ? UNION SELECT r.parent FROM ancestors a
          JOIN cut_premises p ON p.child=a.gap JOIN reductions r ON r.run=p.run
        ) SELECT gap FROM ancestors""", (parent["id"],))}
    tasks = []
    for pos, statement in enumerate(children, 1):
        key = digest(slug + "\n" + statement)[:24]
        child = by_statement.get(statement)
        if child is None:
            child_id = f"L-{slug}-cut-{key}"
            if child_id in gaps:
                raise ValueError("Frozen child ID collides with an existing task")
            wording = descriptions[pos - 1] if descriptions else None
            child = target({
                "id": child_id, "statement": statement, "imports": parent.get("imports", []),
                "plain_statement": wording or {
                    "zh": f"{parent['id']} 的拆题前提 {pos}/{len(children)}",
                    "en": f"Premise {pos}/{len(children)} of a cut of {parent['id']}",
                },
                "program": parent.get("program", "foundation"), "track": parent.get("track"),
                "route_parent": parent.get("route_parent", parent["id"]),
                "cut_origin": {"run": run, "pr": lease["pr"], "head": lease["head"],
                               "position": pos, "contributor_wording": bool(wording)},
                "reductions": True, "depth": parent_depth + 1,
            }, "Conjectures.Cuts.Task" + key)
        if child["id"] in forbidden:
            reason = "cyclic_cut"
        elif not reason and parent_depth + 1 + outgoing.get(child["id"], 0) > MAX_DEPTH:
            reason = "cut_depth_limit"
        tasks.append(child)
    existing = conn.execute(
        "SELECT run FROM reductions WHERE parent=? AND state='live'", (parent["id"],))
    ids = sorted(task["id"] for task in tasks)
    for old_run, in existing:
        if ids == sorted(row[0] for row in conn.execute("SELECT child FROM cut_premises WHERE run=?", (old_run,))):
            reason = "duplicate_cut"
            break
    state = "surplus" if reason else "live"
    if not reason and any(t["id"] in refuted or t.get("refutation", {}).get("status") == "verified" for t in tasks):
        state = "refuted"
        reason = "premise_refuted"
    conn.execute("INSERT INTO reductions VALUES (?,?,?,?,?)",
                 (run, parent["id"], lease["target_module"], state, reason))
    if reason:
        return
    for pos, task in enumerate(tasks):
        if task["id"] not in gaps:
            conn.execute("INSERT INTO goldbach_task_openings VALUES (?,?)", (task["id"], lease["finished_at"]))
            conn.execute("INSERT INTO cut_tasks VALUES (?,?)",
                         (task["id"], json.dumps(task, ensure_ascii=False)))
        conn.execute("INSERT INTO cut_premises VALUES (?,?,?)", (run, pos, task["id"]))


def refutations(conn):
    return {gap: {"status": "verified", "pr": pr, "head": head, "run_id": run, "handle": handle, "module": module}
            for gap, pr, head, run, handle, module in conn.execute("""
                SELECT gap, pr, head, run_id, handle, target_module FROM goldbach_leases
                WHERE kind='refute' AND verdict='ACCEPTED' ORDER BY run_id DESC""")}


# The initial adoption is durable even if a later refutation closes the cut.
# Unadopted attempts never have published premises.
AWARDED_CUTS = """
    FROM reductions AS r
    JOIN goldbach_leases AS l ON l.run_id = r.run
    WHERE l.kind = 'cut' AND l.verdict = 'ACCEPTED' AND r.reason IS NULL
      AND EXISTS (SELECT 1 FROM cut_premises AS p WHERE p.run = r.run)
"""


def public_records(conn, parent_id=None):
    records = {}
    where = "WHERE r.parent=?" if parent_id is not None else ""
    params = (parent_id,) if parent_id is not None else ()
    for run, parent, state, reason, handle, pr, head, child in conn.execute(f"""
        SELECT r.run,r.parent,r.state,r.reason,l.handle,l.pr,l.head,p.child
        FROM reductions r JOIN goldbach_leases l ON l.run_id=r.run
        LEFT JOIN cut_premises p ON p.run=r.run
        {where} ORDER BY r.run,p.position""", params):
        cut = records.setdefault(parent, {}).setdefault(run, {
            "run_id": run, "status": state, "reason": reason, "handle": handle,
            "pr": pr, "head": head, "children": [],
        })
        if child is not None:
            cut["children"].append(child)
            if reason is None:
                cut["points"] = CREDIT_POINTS
    return {gap: list(cuts.values()) for gap, cuts in records.items()}


STATIC_RUN_BASE = 1_000_000_000
STATIC_RUN_SPAN = 900_000_000


def static_reduction_run(parent_id, bridge_id, inputs):
    """Deterministic positive integer run cursor for a static sufficient_reduction."""
    raw = f"static:{parent_id}:{bridge_id}:{','.join(inputs)}".encode("utf-8")
    offset = int.from_bytes(hashlib.sha256(raw).digest()[:8], "big") % STATIC_RUN_SPAN
    return STATIC_RUN_BASE + offset


def assembly_plans(conn, gaps, after=0, *, external_resolver=None):
    """Freeze the exact accepted modules for each complete dynamic cut or static reduction."""
    gaps = catalogue(conn, gaps)

    def evidence(record_row, gap):
        if record_row is None:
            return None
        body, handle, pr, head = record_row
        record = json.loads(body)
        module = record.get("module") or gaps[gap].get("module")
        sha = next((item["sha256"] for item in record["manifest"]["rests_on"] if item["module"] == module), None)
        if sha:
            return dict(gap=gap, run=record["run_id"], module=module, sha256=sha,
                        handle=handle, pr=pr, head=head or record.get("head_sha"))

    records = """SELECT v.body,l.handle,l.pr,l.head FROM verdicts v
                 LEFT JOIN goldbach_leases l ON l.run_id=v.run_id WHERE
                 json_extract(CAST(v.body AS TEXT),'$.verdict')='ACCEPTED' """
    ordinary = records + """AND json_extract(CAST(v.body AS TEXT),'$.lemma_id')=?
                            AND coalesce(json_extract(CAST(v.body AS TEXT),'$.kind'),'prove')='prove'
                            ORDER BY v.run_id, v.attempt LIMIT 1"""
    resolved = {}

    def child_proof(gap):
        if gap not in resolved:
            if gap in gaps:
                cert = conn.execute("SELECT certificate FROM assembled_proofs WHERE gap=?", (gap,)).fetchone()
                resolved[gap] = (json.loads(cert[0])["proof"] if cert else
                                 evidence(conn.execute(ordinary, (gap,)).fetchone(), gap))
            elif external_resolver is not None:
                resolved[gap] = external_resolver(gap)
            else:
                resolved[gap] = None
        return resolved[gap]

    inactive = inactive_tasks(conn)
    refuted = refutations(conn)
    candidates = []

    for run, parent in conn.execute(
        "SELECT run,parent FROM reductions WHERE state='live' AND run>? ORDER BY run", (after,)
    ).fetchall():
        candidates.append((run, "cut", parent, None))

    for parent, gap in gaps.items():
        for spec in gap.get("static_reductions", ()):
            inputs = spec.get("inputs", ())
            bridge = spec.get("bridge")
            if not inputs or not bridge:
                continue
            s_run = static_reduction_run(parent, bridge, inputs)
            if s_run > after:
                candidates.append((s_run, "static_reduction", parent, spec))

    candidates.sort(key=lambda item: item[0])

    for run, kind, parent, spec in candidates:
        if (parent in inactive or parent not in gaps or parent in refuted
                or gaps[parent].get("refutation") or child_proof(parent)):
            continue
        parent_gap = gaps[parent]
        if kind == "cut":
            children = [key for key, in conn.execute(
                "SELECT child FROM cut_premises WHERE run=? ORDER BY position", (run,))]
            if not children or any(
                child not in gaps or child in refuted or gaps[child].get("refutation")
                for child in children
            ):
                continue
            premises = [child_proof(child) for child in children]
            if not all(premises):
                continue
            row = conn.execute(records + "AND v.run_id=? ORDER BY v.attempt LIMIT 1", (run,)).fetchone()
            head_proof = evidence(row, parent)
        else:
            inputs = list(spec["inputs"])
            bridge = spec["bridge"]
            if any(inp in refuted or (inp in gaps and gaps[inp].get("refutation")) for inp in [*inputs, bridge]):
                continue
            premises = [child_proof(inp) for inp in inputs]
            if not all(premises):
                continue
            head_proof = child_proof(bridge)
        if head_proof:
            combined_premises = [*head_proof.get("premises", ()), *premises]
            plan = {
                "parent": parent,
                "run": run,
                "kind": kind,
                "statement": parent_gap["statement"],
                "proof": {**head_proof, "premises": combined_premises},
            }
            if "module" in parent_gap and "file" in parent_gap:
                plan["target_module"] = parent_gap["module"]
                plan["target_file"] = parent_gap["file"]
            yield plan


def plan_hash(plan):
    return digest(json.dumps(plan, sort_keys=True, separators=(",", ":")))


def complete(conn, desk, result, *, external_resolver=None):
    """Compare the worker's pinned plan again inside the transaction recording completion."""
    run, parent = result["run"], result["parent"]
    if type(run) is not int or run <= 0 or not isinstance(result["plan_hash"], str):
        raise ValueError("Invalid assembly receipt")
    existing = conn.execute("SELECT certificate FROM assembled_proofs WHERE gap=?", (parent,)).fetchone()
    if existing:
        return json.loads(existing[0])["plan_hash"] == result["plan_hash"]
    plan = next((
        p for p in assembly_plans(conn, desk.gaps, run - 1, external_resolver=external_resolver)
        if p["run"] == run and p["parent"] == parent
    ), None)
    if not plan or plan_hash(plan) != result["plan_hash"]:
        return False
    module = plan.get("target_module") or ("Conjectures.Cuts.Assembly" + result["plan_hash"][:24])
    source, manifest = result["source"], result["manifest"]
    if not isinstance(source, str) or not isinstance(manifest, dict):
        raise ValueError("Missing assembly source or manifest")
    if not any(m["module"] == module and m["sha256"] == digest(source) for m in manifest["rests_on"]):
        raise ValueError("Missing checked assembly source")
    cert = {
        **result,
        "proof": plan["proof"],
        "kind": plan.get("kind", "cut"),
        "module": module,
        "file": plan.get("target_file") or ("lean/" + module.replace(".", "/") + ".lean"),
        "statement_sha256": digest(plan["statement"]),
    }
    conn.execute("INSERT INTO assembled_proofs VALUES (?,?,?)", (parent, run, json.dumps(cert)))
    conn.execute("UPDATE reductions SET state='completed' WHERE run=?", (run,))
    desk.settle(conn, parent, "prove", int(time.time()))
    return True
