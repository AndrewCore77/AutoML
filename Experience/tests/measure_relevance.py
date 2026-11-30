"""Reproduce the small, labeled 2026-11-30 retrieval pilot using public abstracts."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from experience.db import connect, ingest
from experience.paper_sources import daily_records, paper_record
from experience.search import search


# Titles in the daily cohort were reviewed to select one target per question.
# These are development judgments. Additional answers may also be relevant.
QUERIES = {
    "physics violations in generated videos": "2611.37090",
    "classifier to screen assistant conversations for policy violations": "2611.36611",
    "find events scattered across a lengthy recording": "2611.35465",
    "synthetic indoor environments for spatial reasoning": "2611.37118",
    "reinforcement learning on a single consumer GPU": "2611.37942",
    "describe changes between pictures using language or pictures": "2611.34430",
    "recover geometry when the scene moves": "2611.37946",
    "diagnose failed robot skills": "2611.33560",
    "speculative decoding of the first draft token": "2611.37561",
    "entrance exam for scientific research agents": "2611.34646",
    "benchmark editing existing code": "2611.36565",
    "deploy a language model with ternary weights": "2611.36480",
}
COHORT = set(QUERIES.values()) | {"2611.34529", "2611.32445"}


def evaluate(db):
    rows = []
    for query, arxiv in QUERIES.items():
        entity = db.execute("SELECT uri FROM aliases WHERE arxiv=?", (arxiv,)).fetchone()
        if not entity:
            raise ValueError(f"Missing target paper {arxiv} in corpus")
        hits = search(db, query, limit=5)
        rank = next((i for i, hit in enumerate(hits, 1) if hit["uri"] == entity[0]), None)
        rows.append({"query": query, "arxiv": arxiv, "rank_in_top_5": rank})
    ranks = [row["rank_in_top_5"] for row in rows]
    return {"queries": len(ranks), "paper_count": db.execute(
                "SELECT count(*) FROM docs WHERE kind='paper'").fetchone()[0],
            "hit_at_1_count": ranks.count(1), "hit_at_3_count": sum(bool(r and r <= 3) for r in ranks),
            "mrr_at_5": sum(1 / r for r in ranks if r) / len(ranks), "judgments": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--feed-json", type=Path, help="Captured HF /api/daily_papers array")
    group.add_argument("--db", type=Path, help="Score the existing graph with this same set of targets")
    args = parser.parse_args()
    if args.db:
        db = sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
    else:
        db = connect(":memory:")
    try:
        if not args.db:
            if args.feed_json:
                entries = json.loads(args.feed_json.read_text(encoding="utf-8"))
                papers = [entry["paper"] for entry in entries]
            else:
                papers = daily_records("2026-11-30")
            selected = {row["id"]: row for row in papers if row["id"] in COHORT}
            if set(selected) != COHORT:
                raise ValueError(f"Daily feed missing cohort members: {sorted(COHORT - set(selected))}")
            for row in selected.values():
                ingest(db, paper_record(row))
        print(json.dumps(evaluate(db), indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    main()
