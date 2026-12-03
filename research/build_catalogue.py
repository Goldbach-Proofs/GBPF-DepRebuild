"""Build the compatibility catalogues from legacy entries and per-route sources."""
import argparse
import json
import re
from graphlib import TopologicalSorter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MARK = "route_source"
REFUTATION_DESKS = {
    "goldbach", "twin-primes", "quadratic-primes", "no-three-in-line",
    "square-packing", "log-rank", "joshi-abc", "odd-perfect",
}
COMMUNITY_PROOF = re.compile(
    r"Conjectures\.[A-Z][A-Za-z0-9]*\.[A-Z][A-Za-z0-9]*"
)
CUT_MODULE = re.compile(
    r"Conjectures\.Cuts\.(?:Task|Cut|Refute)[0-9a-f]{24}"
)
HEADER_IMPORT = re.compile(r"^\s*(?:(?:public|meta|private)\s+)*import\s+(?:all\s+)?([A-Za-z0-9_.'«»]+)")


def proof_location(slug, ident):
    prefix = f"L-{slug}-"
    suffix = ident.removeprefix(prefix)
    if suffix == ident or not SLUG.fullmatch(suffix):
        raise ValueError(f"Invalid task ID for {slug}: {ident}")

    def pascal(words):
        return "".join(word.capitalize() for word in words.split("-"))

    # Keep adjacent numeric fields distinct (cert-1-11 and cert-11-1).
    name = pascal(re.sub(r"(?<=\d)-(?=\d)", "-part-", suffix))
    if name[0].isdigit():
        name = "Lemma" + name
    module = f"Conjectures.{pascal(slug)}.{name}"
    return {"module": module, "file": f"lean/{module.replace('.', '/')}.lean"}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def bilingual(value):
    return all(isinstance(value.get(k), str) and value[k].strip() for k in ("zh", "en"))


def _reaches(start, target, graph):
    if start == target:
        return True
    stack = [start]
    visited = {start}
    while stack:
        node = stack.pop()
        for nxt in graph.get(node, ()):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                stack.append(nxt)
    return False


def parse_lean_imports(text):
    """Extract module names imported in a Lean file header, skipping comments."""
    imports = []
    in_block = 0
    for raw_line in text.splitlines():
        line = []
        i = 0
        n = len(raw_line)
        while i < n:
            if in_block > 0:
                if raw_line.startswith("/-", i):
                    in_block += 1
                    i += 2
                elif raw_line.startswith("-/", i):
                    in_block -= 1
                    i += 2
                else:
                    i += 1
            else:
                if raw_line.startswith("--", i):
                    break
                if raw_line.startswith("/-", i):
                    in_block += 1
                    i += 2
                else:
                    line.append(raw_line[i])
                    i += 1
        cleaned = "".join(line).strip()
        if not cleaned or cleaned in {"prelude", "module"}:
            continue
        match = HEADER_IMPORT.match(cleaned)
        if not match:
            break
        imports.append(match.group(1).replace("«", "").replace("»", ""))
    return imports


def _apply_change_sets(root, by_id, adj):
    """Incorporate downward links and formal static reductions from change-sets."""
    cs_dir = root / "change-sets"
    if not cs_dir.is_dir():
        return
    for g in by_id.values():
        g.pop("static_reductions", None)
    for path in sorted(cs_dir.glob("*.json")):
        data = read(path)
        if not isinstance(data, dict) or data.get("version") != 1:
            continue
        req_id = data.get("request_id") or path.stem
        for link in data.get("links", []):
            output = link.get("output")
            if output not in by_id:
                continue
            target_gap = by_id[output]
            raw_inputs = link.get("inputs", [])
            valid_inputs = [i for i in raw_inputs if i in by_id and i != output]
            bridge = link.get("bridge")
            has_valid_bridge = bool(bridge and bridge in by_id and bridge != output)
            candidates = [*valid_inputs, *([bridge] if has_valid_bridge else [])]
            accepted_all = True
            current_deps = list(target_gap.get("depends_on", []))
            for dep in candidates:
                if _reaches(dep, output, adj):
                    accepted_all = False
                    continue
                if dep not in adj[output]:
                    adj[output].add(dep)
                if dep not in current_deps:
                    current_deps.append(dep)
            if current_deps:
                target_gap["depends_on"] = current_deps
            if (link.get("kind") == "sufficient_reduction"
                    and has_valid_bridge
                    and len(valid_inputs) == len(raw_inputs)
                    and valid_inputs
                    and accepted_all):
                reductions = list(target_gap.get("static_reductions", []))
                sig = (tuple(valid_inputs), bridge)
                existing_sigs = {(tuple(r["inputs"]), r["bridge"]) for r in reductions}
                if sig not in existing_sigs:
                    reductions.append({
                        "inputs": valid_inputs,
                        "bridge": bridge,
                        "request_id": req_id,
                    })
                    target_gap["static_reductions"] = reductions


def _sync_track_feeds(gold, by_id):
    """Project cross-track task dependencies onto Goldbach tracks while preserving DAG acyclicity."""
    tracks_by_id = {r["id"]: r for r in gold.get("tracks", [])}
    if not tracks_by_id:
        return
    # In tracks[].feeds, `u in tracks_by_id[t]["feeds"]` means track `t` feeds into downstream track `u`.
    feed_adj = {tid: set(r.get("feeds", [])) & tracks_by_id.keys() for tid, r in tracks_by_id.items()}
    # Ensure existing feeds are acyclic before projecting new edges.
    try:
        tuple(TopologicalSorter({tid: set() for tid in tracks_by_id} | {
            u: {t for t, outs in feed_adj.items() if u in outs} for u in tracks_by_id
        }).static_order())
    except ValueError:
        return
    for gap in gold["gaps"]:
        consumer_track = gap.get("track")
        if consumer_track not in tracks_by_id:
            continue
        for dep_id in gap.get("depends_on", []):
            dep = by_id.get(dep_id)
            if not dep:
                continue
            provider_track = dep.get("track")
            if (not provider_track or provider_track == consumer_track
                    or provider_track not in tracks_by_id):
                continue
            if consumer_track in feed_adj[provider_track]:
                continue
            # Adding provider_track -> consumer_track creates a cycle iff consumer_track already reaches provider_track.
            if not _reaches(consumer_track, provider_track, feed_adj):
                feed_adj[provider_track].add(consumer_track)
                tracks_by_id[provider_track]["feeds"] = list(dict.fromkeys([
                    *tracks_by_id[provider_track].get("feeds", []),
                    consumer_track,
                ]))


def build(root):
    gold = read(root / "gaps.json")
    others = read(root / "problems.json")
    desks = {"goldbach": gold, **others}
    seen = set()
    old_statements = {}
    old_locations = {}
    for slug, desk in desks.items():
        for g in desk["gaps"]:
            if g.get("reductions") and slug not in REFUTATION_DESKS:
                raise ValueError(f"Formal refutations are not enabled for this desk: {g['id']}")
            if MARK in g:
                old_statements[g["id"]] = g["statement"]
                old_locations[g["id"]] = {key: g[key] for key in ("file", "module")}
            else:
                seen.add(g["id"])
        desk["gaps"] = [g for g in desk["gaps"] if MARK not in g]
        key = "tracks" if slug == "goldbach" else "roadmap"
        desk[key] = [r for r in desk[key] if MARK not in r]
        if slug != "goldbach":
            for stage in desk[key]:
                stage["tasks"] = [t for t in stage["tasks"] if MARK not in t]
    tree = root / "problems"
    sources = set(tree.rglob("*.json")) if tree.is_dir() else set()
    consumed = set()
    for path in sorted(tree.glob("*/routes/*/route.json")) if tree.is_dir() else ():
        slug, _, route, _ = path.relative_to(tree).parts
        meta = read(path)
        if slug not in desks or not SLUG.fullmatch(route) or meta.get("id") != route:
            raise ValueError(f"Unknown problem or mismatched route: {path}")
        consumed.add(path)
        desk = desks[slug]
        entries = sorted((path.parent / "tasks").glob("*.json"))
        if not entries:
            raise ValueError(f"Empty route: {path}")
        if slug == "goldbach":
            existing = next((r for r in gold["tracks"] if r["id"] == route), None)
        else:
            stage = meta.get("existing_stage_en")
            existing = next((r for r in desk["roadmap"] if r["en"][0] == stage), None)
            if existing and existing.get("route_id", route) != route:
                raise ValueError(f"Use the existing stage route_id for {path}")
            if stage and not existing:
                raise ValueError(f"Unknown roadmap stage: {stage}")
        if existing is None:
            if not bilingual(meta.get("title", {})) or not bilingual(meta.get("description", {})):
                raise ValueError(f"New route requires bilingual title and description: {path}")
            if slug == "goldbach":
                existing = {k: meta[k] for k in ("id", "title", "description", "feeds")}
                gold["tracks"].append(existing)
            else:
                existing = {k: [meta["title"][k], meta["description"][k]] for k in ("en", "zh")}
                existing["tasks"] = []
                desk["roadmap"].append(existing)
            existing[MARK] = route
        for task in entries:
            g = read(task)
            ident = task.stem
            if (ident != g.get("id") or not ident.startswith(f"L-{slug}-") or ident in seen
                    or not g.get("statement", "").strip() or g.get("track", route) != route):
                raise ValueError(f"Conflicting task ID, route or missing statement: {task}")
            if not isinstance(g.get("reductions", False), bool):
                raise ValueError(f"Expected a boolean reductions setting: {task}")
            if g.get("reductions") and slug not in REFUTATION_DESKS:
                raise ValueError(f"Formal refutations are not enabled for this desk: {task}")
            if not bilingual(g.get("plain_statement", {})) or not bilingual(g.get("brief", {})):
                raise ValueError(f"Missing bilingual task description: {task}")
            if ident in old_statements and g["statement"] != old_statements[ident]:
                raise ValueError(f"Frozen statement changed: {ident}; create a new ID")
            location = old_locations.get(ident) or proof_location(slug, ident)
            for key, expected in location.items():
                if g.get(key, expected) != expected:
                    raise ValueError(f"Unexpected {key} for {ident}")
            g.update(location)
            seen.add(ident)
            consumed.add(task)
            g.update(track=route, route_source=route)
            g.setdefault("imports", [])
            desk["gaps"].append(g)
            if slug != "goldbach":
                existing["tasks"].append({"id": ident, **g["plain_statement"], MARK: route})
    if sources != consumed:
        raise ValueError(f"Unclassified JSON: {sources - consumed}")
    if old_statements.keys() - seen:
        raise ValueError("A published task source was removed")
    for key in ("file", "module"):
        paths = [g[key].casefold() for desk in desks.values() for g in desk["gaps"] if key in g]
        if len(paths) != len(set(paths)):
            raise ValueError(f"Conflicting proof {key} in the catalogue")

    by_id = {g["id"]: g for desk in desks.values() for g in desk["gaps"]}
    all_ids = set(by_id)
    adj = {}
    for g in by_id.values():
        deps = g.get("depends_on", [])
        if MARK in g and not set(deps) <= all_ids:
            raise ValueError(f"Unknown dependency in {g['id']}")
        adj[g["id"]] = set(deps) & all_ids

    _apply_change_sets(root, by_id, adj)

    global_graph = TopologicalSorter()
    for ident, g in by_id.items():
        deps = [d for d in g.get("depends_on", []) if d in all_ids]
        global_graph.add(ident, *deps)
    tuple(global_graph.static_order())

    track_ids = {r["id"] for r in gold["tracks"]}
    for route in gold["tracks"]:
        if MARK in route and not set(route["feeds"]) <= track_ids:
            raise ValueError(f"Unknown downstream track: {route['id']}")
    _sync_track_feeds(gold, by_id)
    return {"gaps.json": gold, "problems.json": others}


def register_community_imports(root, catalogue, *, proof_available=None, read_proof=None):
    """Reconcile ground-truth Lean proof imports into depends_on and register direct imports."""
    gaps = catalogue["gaps.json"]["gaps"] + [
        gap for desk in catalogue["problems.json"].values() for gap in desk["gaps"]
    ]
    sources = (
        {path.stem: path for path in (root / "problems").glob("*/routes/*/tasks/*.json")}
        if (root / "problems").is_dir() else {}
    )
    by_id = {gap["id"]: gap for gap in gaps}
    by_module = {
        gap["module"]: gap["id"]
        for gap in gaps
        if "module" in gap and COMMUNITY_PROOF.fullmatch(gap["module"])
    }

    def _read_verified_source(file):
        if read_proof is not None:
            return read_proof(file)
        proof = root.parent / file
        if proof.is_file() and not proof.is_symlink():
            return proof.read_bytes()
        return None

    available = {}
    code_deps = {gap["id"]: [] for gap in gaps}
    cut_imports = {}
    for gap in gaps:
        module = gap.get("module", "")
        file = f"lean/{module.replace('.', '/')}.lean"
        if not (COMMUNITY_PROOF.fullmatch(module) and gap.get("file") == file):
            continue
        exists = (
            (_read_verified_source(file) is not None)
            if proof_available is None else proof_available(file)
        )
        if not exists:
            continue
        available[gap["id"]] = module
        raw = _read_verified_source(file)
        if raw is None:
            continue
        static_seen = []
        cuts_seen = []
        for imp in parse_lean_imports(raw.decode("utf-8", errors="replace")):
            if imp in by_module and by_module[imp] != gap["id"]:
                dep_id = by_module[imp]
                if dep_id not in static_seen:
                    static_seen.append(dep_id)
            elif CUT_MODULE.fullmatch(imp) and imp not in cuts_seen:
                cuts_seen.append(imp)
        code_deps[gap["id"]] = static_seen
        if cuts_seen:
            cut_imports[gap["id"]] = cuts_seen

    # Ground-truth code imports take precedence over superseded planned depends_on edges.
    adj = {ident: set(deps) for ident, deps in code_deps.items()}
    persisted_deps = {}
    for gap in gaps:
        gap.pop("static_reductions", None)
        ident = gap["id"]
        had_deps = "depends_on" in gap
        kept = []
        for dep in gap.get("depends_on", []):
            if dep in by_id and dep != ident and not _reaches(dep, ident, adj):
                adj[ident].add(dep)
                if dep not in kept:
                    kept.append(dep)
        for dep in code_deps[ident]:
            if dep not in kept:
                kept.append(dep)
        if kept or had_deps:
            gap["depends_on"] = kept
            persisted_deps[ident] = kept
        if ident in cut_imports:
            gap["cut_imports"] = cut_imports[ident]

    # Re-apply change-sets and track feeds cleanly against the updated ground-truth DAG.
    _apply_change_sets(root, by_id, adj)
    _sync_track_feeds(catalogue["gaps.json"], by_id)

    for gap in gaps:
        ident = gap["id"]
        imports = gap.get("imports", [])
        if ident not in available:
            imports = list(dict.fromkeys([
                *imports,
                *(available[dep] for dep in gap.get("depends_on", []) if dep in available),
            ]))
            gap["imports"] = imports
        if ident in sources:
            path = sources[ident]
            source = read(path)
            changed = False
            if ident not in available and imports and source.get("imports") != imports:
                source["imports"] = imports
                changed = True
            # Persist code-discovered or pruned depends_on back to the route task source.
            src_deps = source.get("depends_on")
            target_deps = persisted_deps.get(ident)
            if code_deps[ident] or (src_deps is not None and target_deps != src_deps):
                if target_deps is not None and source.get("depends_on") != target_deps:
                    source["depends_on"] = target_deps
                    changed = True
            if ident in cut_imports and source.get("cut_imports") != cut_imports[ident]:
                source["cut_imports"] = cut_imports[ident]
                changed = True
            if changed:
                write(path, source)


def write(path, data):
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true",
                        help="regenerate the catalogue and register available community dependencies")
    args = parser.parse_args()
    compiled = build(ROOT)
    if args.write:
        register_community_imports(ROOT, compiled)
        for name, data in compiled.items():
            write(ROOT / name, data)
        compiled = build(ROOT)
    for name, data in compiled.items():
        path = ROOT / name
        if data == read(path):
            continue
        if not args.write:
            parser.exit(1, f"{name} needs regeneration: python research/build_catalogue.py --write\n")
        write(path, data)


if __name__ == "__main__":
    main()
