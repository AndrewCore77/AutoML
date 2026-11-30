"""Hybrid retrieval over LPWC RDF, indexed research notes and local embeddings."""

from __future__ import annotations

import ast
import heapq
import json
import math
import re
import struct
from datetime import date
from collections import defaultdict
from urllib.parse import unquote

from .db import clean_vector

LP = "https://linkedpaperswithcode.com/property/"
HISTORY = "https://doi.org/10.5281/zenodo.13881433"
# Only scientific relations propagate rank. rdf:type and generic metadata
# otherwise connect almost every paper in the snapshot in two steps.
LINKS = (
    "hasMethod", "introducedBy", "usesDataset", "hasDataset", "hasTask",
    "hasModel", "usedForTask", "hasEvaluation", "hasEvaluationResult",
    "hasOfficialRepository", "hasRepository", "hasRepositoryReferences",
    "hasDataLoader", "hasSubtask", "hasParent",
)
METRICS = ("metricName", "metricValue", "usesExtraTrainingData")
STOP = frozenset("a an and are as at by for from how in is of on or the to using with".split())
ARXIV = re.compile(r"(?:https?://arxiv\.org/(?:abs|pdf)/|arxiv:\s*)?(\d{4}\.\d{4,5}|[a-z][a-z.\-]+/\d{7})(?:v\d+)?(?:\.pdf)?", re.I)


def _lexical(conn, query, cap):
    tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", query.casefold(), re.UNICODE)))
    tokens = [t for t in tokens if t not in STOP][:32]
    exact = ARXIV.fullmatch(query.strip())
    matches = []
    exact_id = None
    if exact:
        row = conn.execute(
            "SELECT id FROM docs JOIN aliases ON docs.uri=aliases.uri WHERE arxiv=?",
            (exact[1].lower(),),
        ).fetchone()
        if row:
            exact_id = row[0]
            matches.append(exact_id)
    if not tokens:
        return matches, [], exact_id, tokens
    expression = " OR ".join(f'"{token}"' for token in tokens)
    for (doc_id,) in conn.execute(
        """SELECT rowid FROM docs_fts WHERE docs_fts MATCH ?
           AND rank MATCH 'bm25(6.0,1.0)' ORDER BY rank LIMIT ?""", (expression, cap)
    ):
        if doc_id not in matches:
            matches.append(doc_id)
    if exact_id is None and matches:
        marks = ",".join("?" * len(matches))
        row = conn.execute(
            f"SELECT id FROM docs WHERE id IN ({marks}) AND title=? COLLATE NOCASE ORDER BY id LIMIT 1",
            (*matches, query.strip()),
        ).fetchone()
        exact_id = row[0] if row else None
    # Rank claim hits independently. Many excerpts from one paper count once.
    claim_hits = conn.execute(
        """SELECT c.doc_id, c.rowid FROM
           (SELECT rowid,rank AS relevance FROM claims_fts WHERE claims_fts MATCH ?
              ORDER BY rank LIMIT ?) hits JOIN claims c ON c.rowid=hits.rowid
           ORDER BY hits.relevance, c.rowid""",
        (expression, cap * 3),
    )
    return matches, list(claim_hits), exact_id, tokens


def _coverage(conn, tokens, lexical, excerpts):
    """Count distinct query terms in a paper's description or one grounded excerpt."""
    if len(tokens) < 2:
        return {}, {}
    pattern = re.compile(r"(?<![^\W_])(?:" + "|".join(map(re.escape, tokens))
                         + r")(?![^\W_])", re.I)
    matched = {}
    cap = 200  # Bound SQL variables and text decoded per fetch.
    for offset in range(0, len(lexical), cap):
        group = lexical[offset:offset + cap]
        marks = ",".join("?" * len(group))
        for doc, text in conn.execute(
            f"SELECT id,title||' '||substr(body,1,12000) FROM docs WHERE id IN ({marks})", group
        ):
            matched[doc] = set(pattern.findall(text.casefold()))
    claims = {}
    claim_rows = [row[1] for row in excerpts]
    for offset in range(0, len(claim_rows), cap):
        group = claim_rows[offset:offset + cap]
        marks = ",".join("?" * len(group))
        for doc, text in conn.execute(
            f"SELECT doc_id,text||' '||quote FROM claims WHERE rowid IN ({marks})", group
        ):
            words = set(pattern.findall(text.casefold()))
            if len(words) > len(claims.get(doc, ())):
                claims[doc] = words
            if len(words) > len(matched.get(doc, ())):
                matched[doc] = words
    return matched, claims


def _semantic(conn, embedding, cap, *, claims=False):
    if embedding is None:
        return []
    model, dim, normalized = clean_vector(embedding)
    query = struct.unpack(f"<{dim}f", normalized)
    table, key = ("claim_vectors", "claim_id") if claims else ("vectors", "doc_id")
    records = conn.execute(f"SELECT {key},data FROM {table} WHERE model=? AND dim=?", (model, dim))
    try:
        import numpy as np
    except ImportError:
        np = None

    def scores():
        while batch := records.fetchmany(128):
            rows = [(key, data) for key, data in batch if len(data) == dim * 4]
            if np is not None and rows:
                matrix = np.frombuffer(b"".join(data for _, data in rows),
                                       dtype="<f4").reshape(-1, dim)
                # save_vector and clean_vector L2-normalize both sides.
                similarities = np.einsum("ij,j->i", matrix, query)
                for (key, _), similarity in zip(rows, similarities):
                    if similarity > 0 and math.isfinite(similarity):
                        yield float(similarity), -key
            else:
                for key, data in rows:
                    values = struct.unpack(f"<{dim}f", data)
                    similarity = sum(x * y for x, y in zip(query, values))
                    if similarity > 0 and math.isfinite(similarity):
                        yield similarity, -key
    return [-negative_key for _, negative_key in heapq.nlargest(cap, scores())]


def _raw(term):
    if term.startswith("<"):
        return term[1:-1]
    return term


def _label(term):
    if term.startswith('"'):
        # N-Triples keeps datatypes/language tags after the closing quote.
        # Decode only the quoted lexical form; the store retains the full token.
        end = term.rfind('"')
        try:
            return ast.literal_eval(term[:end + 1])
        except (ValueError, SyntaxError):
            return term[1:end]
    return unquote(_raw(term).rstrip("/").rsplit("/", 1)[-1]).replace("-", " ")


class _Graph:
    def __init__(self, conn):
        self.conn = conn
        names = [f"<{LP}{name}>" for name in (*LINKS, *METRICS)]
        params = ",".join("?" * len(names))
        self.pred = {term[len(LP) + 1:-1]: idx for idx, term in conn.execute(
            f"SELECT id,term FROM terms WHERE term IN ({params})", names)}
        self.edge_cache = {}
        self.info_cache = {}
        self.seed_cache = {}
        self.citations = {}
        self.walked = set()
        # A limit per index range is essential: a popular task can have hundreds
        # of thousands of papers. Combine the point lookups in one SQL execution.
        branches = []
        for name in LINKS:
            if name not in self.pred:
                continue
            for inc, start, end in ((0,"s","o"), (1,"o","s")):
                branches.append(
                    f"SELECT '{name}',{inc},target FROM (SELECT {end} AS target FROM triples "
                    f"WHERE {start}=:node AND p={self.pred[name]} ORDER BY {end} LIMIT 17)"
                )
        self.walk_sql = " UNION ALL ".join(branches)

    def node(self, doc_id):
        if doc_id not in self.seed_cache:
            row = self.conn.execute(
                """SELECT t.id FROM docs d JOIN terms t
                   ON t.term=CASE WHEN substr(d.uri,1,2)='_:' THEN d.uri ELSE '<'||d.uri||'>' END
                   WHERE d.id=?""", (doc_id,)
            ).fetchone()
            self.seed_cache[doc_id] = row[0] if row else None
        return self.seed_cache[doc_id]

    def info(self, node):
        if node not in self.info_cache:
            term, doc, title, url = self.conn.execute(
                """SELECT t.term,d.id,d.title,d.url FROM terms t LEFT JOIN docs d ON d.uri=
                   CASE WHEN substr(t.term,1,1)='<' THEN substr(t.term,2,length(t.term)-2)
                        WHEN substr(t.term,1,2)='_:' THEN t.term END WHERE t.id=?""", (node,)
            ).fetchone()
            self.info_cache[node] = (_raw(term), doc, title or _label(term), url)
        return self.info_cache[node]

    def edges(self, node, name, incoming=False):
        key = node, name, incoming
        if key not in self.edge_cache:
            rows = []
            if name in self.pred:
                start, end = ("o", "s") if incoming else ("s", "o")
                rows = [row[0] for row in self.conn.execute(
                    f"SELECT {end} FROM triples WHERE {start}=? AND p=? ORDER BY {end} LIMIT 17",
                    (node, self.pred[name]))]
            self.edge_cache[key] = rows
        return self.edge_cache[key]

    def walk(self, node):
        if node not in self.walked and self.walk_sql:
            self.walked.add(node)
            for name in LINKS:
                if name in self.pred:
                    for inc in (False, True):
                        self.edge_cache[node,name,inc] = []
            for name, inc, target in self.conn.execute(self.walk_sql, {"node": node}):
                self.edge_cache[node,name,bool(inc)].append(target)
        groups = []
        for name in LINKS:
            for incoming in (False, True):
                targets = self.edges(node, name, incoming)
                # Downweight a sampled high-degree hub and keep its fanout small.
                crowded = len(targets) == 17
                if targets:
                    groups.append([(name, incoming, target, crowded)
                                   for target in targets[:4 if crowded else 16]])
        # One representative per predicate/direction before adding siblings.
        # A paper with many methods can still show its dataset and evaluations.
        for offset in range(max(map(len, groups), default=0)):
            for group in groups:
                if len(group) > offset:
                    yield group[offset]

    def edge_source(self, left, name, right):
        key = left, self.pred[name], right
        if key not in self.citations:
            row = self.conn.execute(
                "SELECT source FROM relation_sources WHERE s=? AND p=? AND o=? LIMIT 1", key
            ).fetchone()
            self.citations[key] = row[0] if row else HISTORY
        return self.citations[key]

    def edge_dict(self, node, name, incoming, target):
        left, right = (target, node) if incoming else (node, target)
        return {"from": self.info(left)[0], "predicate": LP + name, "to": self.info(right)[0],
                "source": self.edge_source(left, name, right)}

    def expand(self, seeds):
        strength, paths = defaultdict(float), defaultdict(list)
        for seed_rank, doc in enumerate(seeds):
            seed = self.node(doc)
            if seed is None:
                continue
            per_seed = defaultdict(list)
            bridges = []
            for name, inc, target, hub in self.walk(seed):
                if target == seed:
                    continue
                edge = (seed, name, inc, target)
                doc_id = self.info(target)[1]
                weight = 0.15 if hub else 1.0
                if doc_id is not None:
                    per_seed[doc_id].append((weight, [edge]))
                if not hub and len(bridges) < 8:
                    bridges.append((target, edge))
            for bridge, first in bridges:
                for name, inc, target, hub in self.walk(bridge):
                    if hub or target in (bridge, seed):
                        continue
                    doc_id = self.info(target)[1]
                    if doc_id is not None:
                        per_seed[doc_id].append((0.50, [first, (bridge, name, inc, target)]))
            for candidate, routes in per_seed.items():
                routes.sort(key=lambda item: -item[0])
                strength[candidate] += sum(w for w, _ in routes[:2]) / (1 + 0.3 * seed_rank)
                paths[candidate].extend(route for _, route in routes[:2])
        ranking = sorted(strength, key=lambda key: (-strength[key], key))
        return ranking, paths

    def neighbors(self, node):
        result = []
        for name, incoming, target, _ in self.walk(node):
            raw, _, label, url = self.info(target)
            left, right = (target, node) if incoming else (node, target)
            result.append({"predicate": LP + name, "target": raw, "label": label,
                           "direction": "in" if incoming else "out",
                           "url": url,
                           "source": self.edge_source(left, name, right)})
            if len(result) == 16:
                break
        return result

    def evaluations(self, node, source, kind):
        evaluations = self.edges(node, "hasEvaluation")[:8]
        only_result = bool(self.edges(node, "metricValue"))
        if only_result:
            evaluations = self.edges(node, "hasEvaluationResult", True)[:8]
        elif self.edges(node, "hasEvaluationResult"):
            evaluations = [node] + evaluations
        elif kind in {"dataset", "task", "model"}:
            reference = {"dataset": "hasDataset", "task": "hasTask", "model": "hasModel"}[kind]
            evaluations += self.edges(node, reference, True)[:8]
        facts = []
        for ev in evaluations:
            ev_uri = self.info(ev)[0]
            if ev_uri.startswith("urn:experience:evaluation:"):
                # These are served from evaluations.details, including the protocol.
                continue
            contexts = {"evaluation_uri": ev_uri, "source": source}
            if kind != "paper":
                owners = self.edges(ev, "hasEvaluation", True)
                if owners:
                    contexts["source"] = self.info(owners[0])[3] or source
            for prop, field in (("hasDataset", "dataset"), ("hasTask", "task"), ("hasModel", "model")):
                values = [self.info(t)[2] for t in self.edges(ev, prop)]
                if values:
                    contexts[field] = values[0] if len(values) == 1 else values
            for result in ([node] if only_result else self.edges(ev, "hasEvaluationResult")):
                fact = dict(contexts, result_uri=self.info(result)[0])
                fact["graph_source"] = self.edge_source(ev, "hasEvaluationResult", result)
                for prop, field in (("metricName", "metric"), ("metricValue", "value"),
                                    ("usesExtraTrainingData", "uses_additional_data")):
                    values = [self.info(t)[2] for t in self.edges(result, prop)]
                    if values:
                        fact[field] = values[0] if len(values) == 1 else values
                flag = fact.get("uses_additional_data")
                if type(flag) is str and flag in ("true", "false", "1", "0"):
                    fact["uses_additional_data"] = flag in ("true", "1")
                if "metric" in fact and "value" in fact:
                    facts.append(fact)
                    if len(facts) == 20:
                        return facts
        return facts


def search(conn, query, limit=10, embedding=None, freshness_weight=0.002):
    """Return fused hits with branch ranks, exact graph paths and research evidence."""
    if not isinstance(query, str) or not query.strip() or len(query) > 4096:
        raise ValueError("query must be 1 to 4096 characters")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be 1 to 50")
    if type(freshness_weight) not in (int, float) or not 0 <= freshness_weight <= 0.004:
        raise ValueError("freshness_weight must be between 0 and 0.004")
    cap = max(64, limit * 4)
    lex, excerpts, exact, tokens = _lexical(conn, query, cap)
    dense = _semantic(conn, embedding, cap)
    dense_claim_ids = _semantic(conn, embedding, cap * 2, claims=True)
    dense_claims = []
    for offset in range(0, len(dense_claim_ids), 200):
        group = dense_claim_ids[offset:offset + 200]
        if group:
            marks = ",".join("?" * len(group))
            owners = dict(conn.execute(f"SELECT id,doc_id FROM claims WHERE id IN ({marks})", group))
            dense_claims.extend((owners[cid], cid) for cid in group if cid in owners)
    claim_dense = list(dict.fromkeys(doc for doc, _ in dense_claims))
    claim_ids = list(dict.fromkeys(doc for doc, _ in excerpts))
    graph = _Graph(conn)
    # Each channel supplies seeds, including papers with no overlapping query words.
    seeds = list(dict.fromkeys(lex[:4] + dense[:3] + claim_ids[:2] + claim_dense[:2]))
    related, paths = graph.expand(seeds)
    channels, scores = defaultdict(dict), defaultdict(float)
    for name, ids, weight in (("lexical", lex, 1.0), ("claims", claim_ids, 0.95),
                              ("semantic", dense, 1.0), ("claim_semantic", claim_dense, 1.0),
                              ("graph", related[:cap], 0.7)):
        for rank, doc_id in enumerate(ids, 1):
            channels[doc_id][name] = rank
            evidence_weight = weight
            if name == "graph" and len({route[0][0] for route in paths[doc_id]}) > 1:
                # Multiple independently retrieved anchors support this result.
                evidence_weight = 1.2
            scores[doc_id] += evidence_weight / (60 + rank)
    if exact is not None:
        channels[exact]["exact"] = 1
        scores[exact] += 4.0 / 61
    coverage, claim_coverage = _coverage(conn, tokens, lex, excerpts)
    for doc_id, words in claim_coverage.items():
        if len(words) >= 2:
            # BM25 already ranks lexical documents with collection-wide IDF.
            # Here only calibrate a separate branch: an individual anchored
            # excerpt covering several terms against generic catalog neighbors.
            scores[doc_id] += 2.0 * (len(words) / len(tokens)) ** 2 / 61
    if freshness_weight:
        today = date.today()
        for doc_id in scores:
            row = conn.execute("SELECT published FROM paper_dates WHERE doc_id=?", (doc_id,)).fetchone()
            if row:
                try:
                    age = max(0, (today - date.fromisoformat(row[0])).days)
                except ValueError:
                    continue
                scores[doc_id] += freshness_weight / (1 + age / 365)
    hits = []
    ranked = sorted(scores, key=lambda key: (-scores[key], key))
    for doc_id in ranked[:limit]:
        row = conn.execute("SELECT uri,title,substr(body,1,3500),kind,url,source FROM docs WHERE id=?",
                           (doc_id,)).fetchone()
        hit = dict(zip(("uri","title","body","kind","url","source"), row))
        node = graph.node(doc_id)
        hit.update(score=scores[doc_id], channels=channels[doc_id],
                   matched_terms=sorted(coverage.get(doc_id, ())),
                   paths=[[graph.edge_dict(*edge) for edge in route] for route in paths[doc_id][:3]],
                   neighbors=graph.neighbors(node) if node is not None else [])
        priority = list(dict.fromkeys([rid for did, rid in dense_claims if did == doc_id] +
                                      [rid for did, rid in excerpts if did == doc_id]))[:8]
        claim_query = "SELECT rowid,kind,text,quote,source,section FROM claims WHERE doc_id=?"
        params = [doc_id]
        if priority:
            marks = ",".join("?" * len(priority))
            claim_query += f" ORDER BY rowid IN ({marks}) DESC, rowid"
            params += priority
        else:
            claim_query += " ORDER BY rowid"
        hit["claims"] = [dict(zip(("kind","text","quote","source","section"), r[1:]))
                         for r in conn.execute(claim_query + " LIMIT 8", params)]
        hit["evaluations"] = [json.loads(r[0]) for r in conn.execute(
            "SELECT details FROM evaluations WHERE doc_id=? ORDER BY identity LIMIT 20", (doc_id,))]
        if node is not None and len(hit["evaluations"]) < 20:
            hit["evaluations"] += graph.evaluations(node, hit["url"] or HISTORY,
                                                    hit["kind"])[:20-len(hit["evaluations"])]
        hits.append(hit)
    return hits
