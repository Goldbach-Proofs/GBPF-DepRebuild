#!/usr/bin/env python3
"""Idempotently seed baseline ACCEPTED verdicts into desk SQLite DBs from merged Lean files on disk."""

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

BASELINE_RUN_START = 900_000_000


def ensure_verdicts_schema(conn):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS verdicts ("
        "run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt))"
    )
    conn.execute("""
        CREATE INDEX IF NOT EXISTS accepted_lemma ON verdicts
        (json_extract(CAST(body AS TEXT),'$.lemma_id'), run_id, attempt)
        WHERE json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS accepted_proved_lemma ON verdicts
        (json_extract(CAST(body AS TEXT),'$.lemma_id'))
        WHERE json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
          AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove'
    """)


def seed_desk(db_path: Path, gaps: list[dict], repo_root: Path, run_offset: int) -> tuple[int, int]:
    inserted = 0
    cursor_run = run_offset
    with closing(sqlite3.connect(db_path, timeout=15)) as conn, conn:
        ensure_verdicts_schema(conn)
        existing = {
            row[0]
            for row in conn.execute("""
                SELECT DISTINCT json_extract(CAST(body AS TEXT), '$.lemma_id')
                FROM verdicts
                WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED'
                  AND COALESCE(json_extract(CAST(body AS TEXT), '$.kind'), 'prove') = 'prove'
            """)
        }
        max_run_row = conn.execute(
            "SELECT COALESCE(MAX(run_id), ?) FROM verdicts WHERE run_id >= ?",
            (cursor_run, BASELINE_RUN_START),
        ).fetchone()
        cursor_run = max(cursor_run, int(max_run_row[0]))

        for gap in gaps:
            gid = gap.get("id")
            rel_file = gap.get("file")
            module = gap.get("module")
            if not gid or not rel_file or not module or gid in existing:
                continue
            lean_file = repo_root / rel_file
            if not lean_file.is_file() or lean_file.is_symlink():
                continue
            digest = hashlib.sha256(lean_file.read_bytes()).hexdigest()
            cursor_run += 1
            record = {
                "lemma_id": gid,
                "run_id": cursor_run,
                "run_attempt": 1,
                "kind": "prove",
                "module": module,
                "verdict": "ACCEPTED",
                "manifest": {"rests_on": [{"module": module, "sha256": digest}], "defs": []},
            }
            conn.execute(
                "INSERT INTO verdicts VALUES (?, 1, ?)",
                (cursor_run, json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
            )
            existing.add(gid)
            inserted += 1
    return inserted, cursor_run


def seed_all(repo_root: Path, state_dir: Path) -> dict[str, int]:
    state_dir.mkdir(parents=True, exist_ok=True)
    gb = json.loads((repo_root / "research/gaps.json").read_text(encoding="utf-8"))
    probs_path = repo_root / "research/problems.json"
    probs = json.loads(probs_path.read_text(encoding="utf-8")) if probs_path.is_file() else {}

    desks = {"goldbach": (state_dir / "verdicts.sqlite3", gb.get("gaps", []))}
    for slug, pdata in probs.items():
        desks[slug] = (state_dir / f"{slug}.sqlite3", pdata.get("gaps", []))

    counts = {}
    run_cursor = BASELINE_RUN_START
    for slug, (db_path, gaps) in desks.items():
        added, run_cursor = seed_desk(db_path, gaps, repo_root, run_cursor)
        counts[slug] = added
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    counts = seed_all(args.repo.resolve(), args.state_dir.resolve())
    print(json.dumps({"seeded": counts, "total_seeded": sum(counts.values())}, indent=2))


if __name__ == "__main__":
    main()
