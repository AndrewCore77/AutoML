"""Build a three-paper forecasting catalog. --fetch also requests current HF abstracts."""

import argparse
from contextlib import closing
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from experience.db import connect, entity_uri, ingest
from experience.paper_sources import HF, LPWC, base_id, paper_record, relation, repo_relation, request


# arXiv v1 fixes the edition for each short source fragment. The explanatory
# notes are editorial. The original abstracts are only downloaded on request.
PAPERS = [
    ("2403.07815", "Chronos: Learning the Language of Time Series", "2024-03-12",
     "Chronos converts a sequence of numerical observations to discrete tokens.",
     "scaling and quantization into a fixed vocabulary", "amazon-science/chronos-forecasting"),
    ("2510.15821", "Chronos-2: From Univariate to Universal Forecasting", "2025-10-17",
     "Chronos-2 allows related series to share information during prediction.",
     "efficient information sharing across multiple time series within a group", "amazon-science/chronos-forecasting"),
    ("2501.02945", "The Tabular Foundation Model TabPFN Outperforms Specialized Time Series Forecasting Models Based on Simple Features",
     "2025-01-06", "TabPFN-TS frames forecasting as a tabular regression task with engineered inputs.",
     "pairs TabPFN with simple feature engineering", "PriorLabs/tabpfn-time-series"),
]


def build(db, fetch=False):
    for identifier, title, published, note, quote, repo in PAPERS:
        source = "https://arxiv.org/abs/" + identifier + "v1"
        if fetch:
            detail = request(f"{HF}/papers/{identifier}")
            if base_id(detail["id"]) != identifier:
                raise ValueError(f"Unexpected paper for {identifier}")
            record = paper_record(detail)
        else:
            record = {"arxiv_id": identifier, "title": title, "abstract": "", "published": published,
                      "url": source, "source": source, "relations": [], "claims": []}
            # Rerunning the offline example after --fetch preserves the provenance
            # of the full abstract currently stored in this database.
            existing = db.execute("SELECT title,url,source FROM docs WHERE uri=?",
                                  (entity_uri(db, identifier),)).fetchone()
            if existing and existing["source"].startswith(("https://", "http://")):
                record.update(dict(existing))
        repo_url = "https://github.com/" + repo
        record["relations"].extend([
            relation("hasTask", LPWC + "task/time-series-forecasting", "Time series forecasting", "task", source),
            repo_relation(repo_url, repo_url, official=True),
        ])
        record["claims"].append({"kind": "principle", "text": note, "quote": quote,
                                 "section": "Abstract", "source": source, "passage": quote})
        ingest(db, record)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/forecasting-demo.sqlite3")
    parser.add_argument("--fetch", action="store_true")
    args = parser.parse_args()
    with closing(connect(args.db)) as db:
        build(db, args.fetch)
    print(f"Indexed {len(PAPERS)} papers in {args.db}")
