"""Small, outbound-only Honor worker. Run python -m experience.worker --help."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode

from .deep_read import BudgetExhausted, extract, read_full_text
from .embedding import document_text
from .paper_sources import HF, PWC, base_id, catalog_details, daily_records, http_url, paper_record, request
from . import semantic_filter as sf

DAY = 86400
TOPICS = sf.TOPICS


def utf8_console():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def output(message, *, error=False):
    stream = sys.stderr if error else sys.stdout
    try:
        print(message, file=stream, flush=True)
    except UnicodeEncodeError:
        # A caller may redirect a configured UTF-8 stream to a legacy Windows pipe.
        print(str(message).encode("ascii", "backslashreplace").decode("ascii"),
              file=stream, flush=True)


def log(message):
    output(datetime.now(timezone.utc).isoformat(timespec="seconds") + " " + message)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def open_state(path, server, embed_model, classifier_version=None):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS queue(id TEXT PRIMARY KEY, hf TEXT NOT NULL, seen TEXT NOT NULL,
            due REAL NOT NULL DEFAULT 0, delivered TEXT, pending TEXT, retry_at REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS queue_due ON queue(due,id);
        CREATE TABLE IF NOT EXISTS vectors(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS classifier_vectors(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(queue)")}
    if "relevant" not in columns:
        db.execute("ALTER TABLE queue ADD COLUMN relevant INTEGER")
    if "deep_done" not in columns:
        db.execute("ALTER TABLE queue ADD COLUMN deep_done INTEGER NOT NULL DEFAULT 0")
    for name, definition in (("topics", "TEXT"), ("priority", "INTEGER NOT NULL DEFAULT 0"),
                             ("analysis", "TEXT"), ("text_failures", "INTEGER NOT NULL DEFAULT 0"),
                             ("scores", "TEXT"), ("classifier_version", "TEXT"),
                             ("screening_vector", "TEXT"),
                             ("screening_sent", "INTEGER NOT NULL DEFAULT 0"),
                             ("screening_pending", "TEXT"),
                             ("screening_retry_at", "REAL NOT NULL DEFAULT 0")):
        if name not in columns:
            db.execute(f"ALTER TABLE queue ADD COLUMN {name} {definition}")
    old = db.execute("SELECT v FROM settings WHERE k='target'").fetchone()
    if old and old[0] != server:
        db.close()
        raise ValueError("Choose a separate --state file for this graph server")
    with db:
        db.execute("INSERT OR IGNORE INTO settings VALUES('target',?)", (server,))
        policy = db.execute("SELECT v FROM settings WHERE k='relevance_policy'").fetchone()
        classifier_version = classifier_version or sf.version("embeddinggemma", sf.thresholds())
        if not policy or policy[0] != classifier_version:
            # Recheck old positive and negative decisions; retain pending packages and deep analysis.
            db.execute("UPDATE queue SET relevant=NULL,due=0,screening_sent=0 WHERE relevant IS NOT NULL")
            db.execute("INSERT OR REPLACE INTO settings VALUES('relevance_policy',?)", (classifier_version,))
        previous = db.execute("SELECT v FROM settings WHERE k='model'").fetchone()
        if previous and previous[0] != (embed_model or ""):
            db.execute("UPDATE queue SET due=0, deep_done=0 WHERE relevant IS NOT 0")
        db.execute("INSERT OR REPLACE INTO settings VALUES('model',?)", (embed_model or "",))
    return db


def discover(db, today, days, requested, get=request):
    if requested:
        cohorts = [requested]
    else:
        # Always poll newest cohorts first. Persist a separate cursor for the historical sweep.
        cohorts = [today - timedelta(days=offset) for offset in range(days)]
        cursor = db.execute("SELECT v FROM settings WHERE k='backfill_day'").fetchone()
        older = date.fromisoformat(cursor[0]) if cursor else today - timedelta(days=days)
        if older > date.min and older < today - timedelta(days=days - 1):
            cohorts.append(older)
    count = 0
    for day in cohorts:
        stamp = day.isoformat()
        discovered = daily_records(stamp, get)
        valid = 0
        with db:
            for paper in discovered:
                try:
                    kept = {k: paper[k] for k in ("id", "title", "summary", "publishedAt", "authors", "githubRepo",
                                                   "projectPage") if k in paper}
                    # Author avatars, upvotes and unrelated feed metadata should not trigger re-indexing.
                    kept["authors"] = [{"name": a["name"]} for a in kept.get("authors") or []
                                       if isinstance(a, dict) and a.get("name")]
                    paper_record(kept)
                    db.execute("""INSERT INTO queue(id,hf,seen) VALUES(?,?,?)
                        ON CONFLICT(id) DO UPDATE SET due=CASE WHEN queue.hf<>excluded.hf OR ? THEN 0 ELSE due END,
                        relevant=CASE WHEN queue.hf<>excluded.hf OR ? THEN NULL ELSE queue.relevant END,
                        screening_sent=CASE WHEN queue.hf<>excluded.hf OR ? THEN 0 ELSE queue.screening_sent END,
                        hf=excluded.hf, seen=MAX(queue.seen,excluded.seen)""",
                               (base_id(kept["id"]), encoded(kept), stamp, bool(requested), bool(requested),
                                bool(requested)))
                    valid += 1
                except (ValueError, TypeError, KeyError, AttributeError, UnicodeError) as exc:
                    identifier = paper.get("id", "?") if isinstance(paper, dict) else "?"
                    log(f"Skipping invalid HF paper {str(identifier)!r}: {exc}")
            if not requested and day == cohorts[-1] and day < today - timedelta(days=days - 1):
                previous = (day - timedelta(days=1)).isoformat() if day > date.min else date.min.isoformat()
                db.execute("INSERT OR REPLACE INTO settings VALUES('backfill_day',?)", (previous,))
            if not requested:
                db.execute("""INSERT INTO settings VALUES('last_day',?) ON CONFLICT(k)
                              DO UPDATE SET v=MAX(settings.v,excluded.v)""", (stamp,))
        count += valid
    return count


def embed_texts(texts, model, ollama, post):
    response = post(ollama.rstrip("/") + "/api/embed", {"input": texts, "model": model}, timeout=300)
    vectors = response["embeddings"]
    if len(vectors) != len(texts):
        raise ValueError("Ollama returned an unexpected embedding count")
    for vector in vectors:
        if not (isinstance(vector, list) and 0 < len(vector) <= 8192
                and all(type(v) in (int, float) and math.isfinite(v) for v in vector) and any(vector)):
            raise ValueError("Ollama returned an invalid embedding")
    return vectors


def classification_vectors(db, texts, model, ollama, post=request, batch_size=16):
    """Cache semantic input vectors apart from graph search vectors; embed misses in batches."""
    keys = [digest(encoded(["classifier-input-v1", model, text])) for text in texts]
    found = {}
    for key in keys:
        if key not in found:
            row = db.execute("SELECT value FROM classifier_vectors WHERE key=?", (key,)).fetchone()
            if row:
                found[key] = json.loads(row[0])
    missing = [(key, text) for key, text in zip(keys, texts) if key not in found]
    for offset in range(0, len(missing), batch_size):
        group = missing[offset:offset + batch_size]
        vectors = embed_texts([text for _, text in group], model, ollama, post)
        with db:
            for (key, _), vector in zip(group, vectors):
                found[key] = sf.normalize(vector)
                db.execute("INSERT OR REPLACE INTO classifier_vectors VALUES(?,?)", (key, encoded(found[key])))
    return [found[key] for key in keys]


def stage_screenings(db, args, post=request):
    """Queue shallow decisions for Mac, including old decisions, without deep reading."""
    rows = db.execute("""SELECT * FROM queue WHERE relevant IS NOT NULL AND scores IS NOT NULL
        AND screening_sent=0 ORDER BY seen DESC,id LIMIT ?""", (args.limit * 4,)).fetchall()
    prepared, missing = [], []
    for row in rows:
        try:
            record = paper_record(json.loads(row["hf"]))
            vector = json.loads(row["screening_vector"]) if row["screening_vector"] else None
            prepared.append((row, record, vector))
            if vector is None:
                missing.append((len(prepared) - 1, sf.input_text(record["title"], record["abstract"])))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            log(f"Screening packet pending {row['id']}: {exc}")
    if missing:
        model = getattr(args, "classifier_model", "embeddinggemma")
        vectors = classification_vectors(db, [text for _, text in missing], model,
                                         args.ollama, post, getattr(args, "classifier_batch", 16))
        for (index, _), vector in zip(missing, vectors):
            row, record, _ = prepared[index]
            prepared[index] = (row, record, vector)
            with db:
                db.execute("UPDATE queue SET screening_vector=? WHERE id=? AND screening_vector IS NULL",
                           (encoded(vector), row["id"]))
    staged = 0
    for row, record, vector in prepared:
        try:
            packet = {key: record[key] for key in ("arxiv_id", "title", "abstract", "published", "url", "source")}
            packet["metadata"] = {key: value for key, value in json.loads(row["hf"]).items()
                                  if key not in ("title", "summary")}
            packet["screening_only"] = True
            packet["screening"] = {
                "relevant": bool(row["relevant"]), "topics": json.loads(row["topics"] or "[]"),
                "scores": json.loads(row["scores"]),
                "classifier_version": row["classifier_version"],
                "embedding": {"model": getattr(args, "classifier_model", "embeddinggemma"), "vector": vector},
            }
            payload = encoded(packet)
            with db:
                changed = db.execute("UPDATE queue SET screening_pending=?,screening_retry_at=0 WHERE id=? AND "
                                     "COALESCE(screening_pending,'')<>?", (payload, row["id"], payload)).rowcount
            staged += changed
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            log(f"Screening packet pending {row['id']}: {exc}")
    return staged


def embedding(record, model, ollama, db, post=request):
    text = document_text(record["title"], record["abstract"])
    key = digest(encoded([model, text]))
    cached = db.execute("SELECT value FROM vectors WHERE key=?", (key,)).fetchone()
    if cached:
        return {"model": model, "vector": json.loads(cached[0])}
    vector, = embed_texts([text], model, ollama, post)
    with db:
        db.execute("INSERT OR REPLACE INTO vectors VALUES(?,?)", (key, encoded(vector)))
    return {"model": model, "vector": vector}


def batches(record):
    # The ingest endpoint accepts additive updates. Large benchmark papers can report thousands of scores.
    base = {k: v for k, v in record.items() if k not in ("relations", "evaluations", "claims")}
    groups = [(k, record.get(k, []), n) for k, n in (("relations", 250), ("evaluations", 100), ("claims", 40))]
    for offset in range(max([1] + [(len(values) + n - 1) // n for _, values, n in groups])):
        item = dict(base)
        if offset:
            item.pop("embedding", None)
        for key, values, n in groups:
            item[key] = values[offset * n:(offset + 1) * n]
        yield item


def deliver(db, server, token, post=request, limit=4, timeout=5):
    """Drain a small bounded batch; a failed connection never escapes into indexing."""
    total, connected = 0, None
    now = time.time()
    rows = db.execute("""SELECT id,pending,screening_pending,relevant,retry_at,screening_retry_at FROM queue
        WHERE relevant IS NOT NULL AND ((screening_pending IS NOT NULL AND screening_retry_at<=?) OR
        (pending IS NOT NULL AND relevant=1 AND retry_at<=?))
        ORDER BY seen DESC,id LIMIT ?""", (now, now, limit)).fetchall()
    for row in rows:
        for column in ("screening_pending", "pending"):
            retry_column = "screening_retry_at" if column == "screening_pending" else "retry_at"
            if (not row[column] or row[retry_column] > now or
                    (column == "pending" and row["relevant"] != 1)):
                continue
            try:
                packet = json.loads(row[column])
                endpoint = "/v1/screenings" if column == "screening_pending" else "/v1/ingest"
                for batch in batches(packet):
                    response = post(server + endpoint, batch, token=token, timeout=timeout, retries=1)
                    if not isinstance(response, dict) or response.get("arxiv_id") != row["id"]:
                        raise ValueError("Graph server did not acknowledge the expected arXiv ID")
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                connected = isinstance(exc, HTTPError) and exc.code in (400, 404, 413, 422)
                delay = 3600 if connected else 15
                with db:
                    db.execute(f"UPDATE queue SET {retry_column}=? WHERE id=? AND {column}=?",
                               (time.time() + delay, row["id"], row[column]))
                log(f"Mac unavailable or rejected {row['id']}: {exc}; pending package retained")
                continue
            with db:
                if column == "screening_pending":
                    db.execute("UPDATE queue SET screening_pending=NULL,screening_sent=1,screening_retry_at=0 "
                               "WHERE id=? AND screening_pending=?", (row["id"], row[column]))
                else:
                    db.execute("UPDATE queue SET delivered=?,pending=NULL,retry_at=0,due=0,"
                               "deep_done=CASE WHEN ? THEN 1 ELSE deep_done END WHERE id=? AND pending=?",
                               (digest(row[column]), bool(packet.get("claims")), row["id"], row[column]))
            total += 1
            connected = True
    return total, connected


def delivery_loop(state_path, server, token, stop, wakeup, status, post=request):
    db = sqlite3.connect(state_path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        backoff = 5
        while not stop.is_set():
            try:
                sent, connected = deliver(db, server, token, post)
                pending = db.execute("SELECT COALESCE(SUM((pending IS NOT NULL) + "
                                     "(screening_pending IS NOT NULL)),0) FROM queue").fetchone()[0]
            except Exception as exc:
                sent, connected, pending = 0, False, -1
                log(f"Delivery loop error: {exc}; pending packages retained")
            if connected is not None:
                status["connection"] = "online" if connected else "offline"
            status["delivered"] += sent
            if sent or connected is False:
                log(f"Delivery: connection={status['connection']} delivered={status['delivered']} pending={pending}")
            backoff = min(backoff * 2, 300) if connected is False else 5
            wakeup.wait(backoff if status["connection"] == "offline" else 5 if pending else 30)
            wakeup.clear()
    finally:
        db.close()


def refresh(db, args, token, get=request, post=request, delivery_status=None, wakeup=None):
    now = time.time()
    started_cycle = time.monotonic()
    budget_seconds = getattr(args, "budget_minutes", 60) * 60
    deadline = started_cycle + budget_seconds
    classification_deadline = started_cycle + min(budget_seconds * 0.25, 300)
    today = datetime.now(timezone.utc).date()
    errors = 0
    accepted = rejected = 0
    classification_seconds = deep_analysis_seconds = 0.0
    score_samples = {topic: [] for topic in TOPICS}
    try:
        found = discover(db, today, args.days, args.date, get)
    except (OSError, ValueError, KeyError) as exc:
        output(f"Discovery incomplete: {exc}", error=True)
        found, errors = 0, 1
    # Embed a bounded group before loading the generative model for deep reading.
    classification_started = time.monotonic()
    candidates = []
    for row in db.execute("SELECT * FROM queue WHERE due<=? AND relevant IS NULL ORDER BY seen DESC,id LIMIT ?",
                          (now, args.limit * 4)).fetchall():
        try:
            candidates.append((row, paper_record(json.loads(row["hf"]))))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            log(f"Classification pending {row['id']}: {exc}")
            with db:
                db.execute("UPDATE queue SET due=? WHERE id=?", (now + 3600, row["id"]))
            errors += 1
    if candidates and time.monotonic() + 5 < min(deadline, classification_deadline):
        try:
            model = getattr(args, "classifier_model", "embeddinggemma")
            values = sf.thresholds(getattr(args, "classifier_thresholds", None), model)
            version = sf.version(model, values)
            profiles = classification_vectors(db, sf.profile_texts(), model, args.ollama, post,
                                              getattr(args, "classifier_batch", 16))
            for offset in range(0, len(candidates), getattr(args, "classifier_batch", 16)):
                if time.monotonic() + 5 >= min(deadline, classification_deadline):
                    break
                group = candidates[offset:offset + getattr(args, "classifier_batch", 16)]
                texts = [sf.input_text(record["title"], record["abstract"]) for _, record in group]
                vectors = classification_vectors(db, texts, model, args.ollama, post,
                                                 getattr(args, "classifier_batch", 16))
                for (row, record), vector in zip(group, vectors):
                    try:
                        decision = sf.decide(sf.scores(vector, profiles), values)
                        with db:
                            db.execute("UPDATE queue SET relevant=?,topics=?,priority=?,scores=?,classifier_version=?,"
                                       "screening_vector=?,screening_sent=0,due=? WHERE id=?",
                                       (int(decision["relevant"]), encoded(decision["topics"]), decision["priority"],
                                        encoded(decision["scores"]), version, encoded(vector),
                                        now if decision["relevant"] else 253402300799.0, row["id"]))
                        accepted += int(decision["relevant"])
                        rejected += int(not decision["relevant"])
                        for topic, score in decision["scores"].items():
                            score_samples[topic].append(score)
                        log(f"Classified {record['title']!r}: topics={decision['topics']} "
                            f"scores={decision['scores']} accepted={decision['relevant']} "
                            f"priority={decision['priority']} classifier={version}")
                    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError) as exc:
                        with db:
                            db.execute("UPDATE queue SET due=? WHERE id=?", (now + 3600, row["id"]))
                        log(f"Classification pending {record['title']!r}: {exc}")
                        errors += 1
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Already classified rows remain committed; the rest are retried next cycle.
            log(f"Semantic classification paused: {exc}")
            errors += 1
    classification_seconds = time.monotonic() - classification_started
    staged_screenings = 0
    if time.monotonic() + 5 < deadline:
        try:
            staged_screenings = stage_screenings(db, args, post)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log(f"Screening delivery staging paused: {exc}; decisions retained")
            errors += 1
    if staged_screenings and wakeup is not None:
        wakeup.set()
    rows = db.execute("SELECT * FROM queue WHERE due<=? AND relevant=1 ORDER BY seen DESC,priority DESC,id LIMIT ?",
                      (now, args.limit)).fetchall()
    processed = 0
    for row in rows:
        if time.monotonic() + 5 >= deadline:
            break
        started = time.monotonic()
        try:
            record = paper_record(json.loads(row["hf"]))
            topics = json.loads(row["topics"] or "[]")
            analysis = json.loads(row["analysis"]) if row["analysis"] else None
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError) as exc:
            output(f"{row['id']}: invalid HF metadata; retained for refresh: {exc}", error=True)
            with db:
                db.execute("UPDATE queue SET due=? WHERE id=?", (now + DAY, row["id"]))
            errors += 1
            continue
        log(f"Processing {record['title']!r}: topics={topics} priority={row['priority']}")
        if not row["deep_done"]:
            deep_started = time.monotonic()
            try:
                if analysis is None:
                    markdown, source = read_full_text(row["id"])
                    if source.startswith("https://arxiv.org/html/"):
                        log(f"Using arXiv full text for {record['title']!r} after PWC was unavailable")
                    analysis = {"markdown": markdown, "source": source, "claims": [], "next": 0}
                    with db:
                        db.execute("UPDATE queue SET analysis=?,text_failures=0 WHERE id=?",
                                   (encoded(analysis), row["id"]))
                if not analysis.get("complete"):
                    def checkpoint(next_passage, total, claims):
                        analysis.update(next=next_passage, claims=claims)
                        with db:
                            db.execute("UPDATE queue SET analysis=? WHERE id=?", (encoded(analysis), row["id"]))
                        log(f"Analysis {record['title']!r}: {next_passage}/{total} passages, {len(claims)} claims")
                    claims = extract(analysis["markdown"], analysis["source"], args.llm_model,
                                     args.ollama, min(args.max_passages, 10), post,
                                     start=analysis["next"], claims=analysis["claims"],
                                     on_progress=checkpoint, deadline=deadline,
                                     num_ctx=getattr(args, "num_ctx", 4096),
                                     num_predict=getattr(args, "num_predict", 800))
                    if claims:
                        analysis = {"source": analysis["source"], "claims": claims, "complete": True}
                    else:
                        analysis.update(claims=[], next=0)
                    with db:
                        db.execute("UPDATE queue SET analysis=? WHERE id=?", (encoded(analysis), row["id"]))
                if not analysis["claims"]:
                    raise ValueError("No grounded claims extracted")
            except BudgetExhausted:
                log(f"Budget reached during {record['title']!r}; progress saved")
                break
            except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError) as exc:
                failures = row["text_failures"] + 1
                delay = min(DAY, 3600 * 2 ** min(failures - 1, 5))
                log(f"Full text or analysis pending {record['title']!r}: {exc}; retry in {delay}s")
                with db:
                    db.execute("UPDATE queue SET due=?,text_failures=? WHERE id=?",
                               (now + delay, failures, row["id"]))
                errors += 1
                continue
            finally:
                deep_analysis_seconds += time.monotonic() - deep_started
        try:
            catalogued = catalog_details(record, get)
            if not catalogued:
                # Same per-paper detail endpoint as the upstream HF importer. 404 can mean a delisted paper.
                try:
                    detail = get(f"{HF}/papers/{quote(row['id'], safe='')}")
                except HTTPError as exc:
                    if exc.code != 404:
                        raise
                else:
                    if base_id(detail.get("id")) != row["id"]:
                        raise ValueError("HF detail returned a different paper")
                    record = paper_record({**json.loads(row["hf"]), **detail})
            recent = today - date.fromisoformat(row["seen"]) < timedelta(days=28)
            due = now + (DAY if not catalogued else 7 * DAY) if recent else 253402300799.0
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log(f"Catalog enrichment pending {record['title']!r}: {exc}")
            # Still send the HF metadata. Never send a partial catalog evaluation page.
            record, due, errors = paper_record(json.loads(row["hf"])), now + 3600, errors + 1
        # Catalog/detail fallback may replace the whole record; restore saved research evidence.
        if analysis and analysis.get("complete"):
            record["claims"] = analysis["claims"]
        try:
            if args.embed_model:
                # Surface a stopped Ollama server once. The queue remains eligible on the next invocation.
                record["embedding"] = embedding(record, args.embed_model, args.ollama, db, post)
                if record.get("claims"):
                    missing = [claim for claim in record["claims"]
                               if claim.get("embedding", {}).get("model") != args.embed_model]
                    vectors = embed_texts([claim["text"] for claim in missing],
                                          args.embed_model, args.ollama, post) if missing else []
                    for claim, vector in zip(missing, vectors):
                        claim["embedding"] = {"model": args.embed_model, "vector": vector}
                    if analysis and analysis.get("complete") and missing:
                        analysis["claims"] = record["claims"]
                        with db:
                            db.execute("UPDATE queue SET analysis=? WHERE id=?", (encoded(analysis), row["id"]))
            # Different catalog observations may lead to the same paper→task or paper→dataset link.
            record["relations"] = list({encoded(edge): edge for edge in record["relations"]}.values())
            payload = encoded(record)
            with db:
                db.execute("UPDATE queue SET due=?,pending=CASE WHEN pending IS NULL AND ?<>COALESCE(delivered,'') "
                           "THEN ? ELSE pending END,deep_done=CASE WHEN ? THEN 1 ELSE deep_done END WHERE id=?",
                           (due, digest(payload), payload, bool(record.get("claims")), row["id"]))
            if wakeup is not None:
                wakeup.set()
            processed += 1
            remaining_now = db.execute("SELECT count(*) FROM queue WHERE due<=? AND relevant IS NOT 0", (now,)).fetchone()[0]
            log(f"Finished {record['title']!r}: {time.monotonic()-started:.1f}s, "
                f"{len(record.get('claims', []))} claims, queue={remaining_now}")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError) as exc:
            with db:
                db.execute("UPDATE queue SET due=? WHERE id=?", (now + 3600, row["id"]))
            log(f"Paper packaging pending {record['title']!r}: {exc}; analysis retained")
            errors += 1
            continue
    remaining = db.execute("SELECT count(*) FROM queue WHERE due<=? AND relevant IS NOT 0", (now,)).fetchone()[0]
    pending = db.execute("SELECT COALESCE(SUM((pending IS NOT NULL) + "
                         "(screening_pending IS NOT NULL)),0) FROM queue").fetchone()[0]
    pending_blocked = db.execute("SELECT count(*) FROM queue WHERE pending IS NOT NULL AND relevant IS NOT 1").fetchone()[0]
    status = delivery_status or {"connection": "separate", "delivered": 0}
    distribution = {topic: [round(min(items), 3), round(sorted(items)[len(items)//2], 3),
                            round(max(items), 3)] for topic, items in score_samples.items() if items}
    throughput = (accepted + rejected) / classification_seconds if classification_seconds else 0.0
    log(f"Cycle: discovered={found} accepted={accepted} rejected={rejected} processed={processed} "
        f"classification_s={classification_seconds:.1f} deep_analysis_s={deep_analysis_seconds:.1f} "
        f"classification_papers_per_s={throughput:.2f} score_min_median_max={encoded(distribution)} "
        f"screenings_staged={staged_screenings} pending={pending} "
        f"pending_blocked={pending_blocked} "
        f"delivered={status['delivered']} connection={status['connection']} due={remaining} errors={errors}")
    return errors, remaining


def embed_history(args, token, io=request):
    after, handled, saved = 0, 0, 0
    claims = getattr(args, "command", "embed-history") == "embed-claims"
    while handled < args.limit:
        query = urlencode({"model": args.model, "after": after, "limit": min(4, args.limit - handled),
                           "kind": "claims" if claims else "documents"})
        jobs = io(args.server + "/v1/embedding-jobs?" + query, token=token)["jobs"]
        if not jobs:
            break
        vectors = embed_texts([job["text"] for job in jobs], args.model, args.ollama, io)
        for job, vector in zip(jobs, vectors):
            try:
                response = io(args.server + "/v1/embeddings", {"id": job["id"], "sha256": job["sha256"],
                              "kind": "claim" if claims else "document",
                              "embedding": {"model": args.model, "vector": vector}}, token=token)
                if response.get("stored") is not True:
                    raise ValueError("Graph server did not acknowledge the embedding")
                saved += 1
            except HTTPError as exc:
                if exc.code != 409:  # Concurrent edit; eligible on next run with its new hash.
                    raise
            handled += 1
        after = jobs[-1]["id"]
    output(f"{'Claim' if claims else 'Historical document'} embeddings stored {saved}; "
           f"stale {handled-saved}; limit {args.limit}")
    return 0


def deepen(args, token):
    identifier = base_id(args.arxiv_id)
    # Historical readers often select a paper before it appears in a daily feed.
    try:
        hf = request(f"{HF}/papers/{quote(identifier, safe='')}")
        if base_id(hf.get("id")) != identifier:
            raise ValueError("HF detail returned a different paper")
        record = paper_record(hf)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        locator = f"{PWC}/papers/{quote(identifier, safe='')}"
        data = request(locator)
        if base_id(data["arxiv_id"]) != identifier:
            raise ValueError("PWC detail returned a different paper")
        record = paper_record({"id": identifier, "title": data["title"], "summary": data["abstract"],
                               "publishedAt": data.get("published")})
        record["source"] = locator
    if args.markdown:
        if not http_url(args.source_url):
            raise ValueError("--markdown requires --source-url pointing to the paper or exact edition")
        if Path(args.markdown).stat().st_size > 4_000_000:
            raise ValueError("Supply at most 4 MB of selected Markdown")
        markdown, source = Path(args.markdown).read_text(encoding="utf-8"), args.source_url
    else:
        markdown, source = read_full_text(args.arxiv_id)
    record["claims"] = extract(markdown, source, args.llm_model, args.ollama, args.max_passages,
                               num_ctx=args.num_ctx, num_predict=args.num_predict)
    if not record["claims"]:
        output("No directly supported quotes selected. The graph was not updated.")
        return 0
    response = request(args.server + "/v1/ingest", record, token=token)
    if response.get("arxiv_id") != identifier:
        raise ValueError("Graph server did not acknowledge the expected arXiv ID")
    output(f"Uploaded {len(record['claims'])} cited passages for {identifier}")
    return 0


def main(argv=None):
    utf8_console()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--server", default=os.getenv("EXPERIENCE_SERVER", "http://127.0.0.1:8765"))
    common.add_argument("--ollama", default=os.getenv("EXPERIENCE_OLLAMA", "http://127.0.0.1:11434"))
    sync = sub.add_parser("sync", parents=[common], help="Discover recent HF papers and enrich from Papers with Code")
    sync.add_argument("--days", type=int, default=7, help="Rolling HF calendar days to revisit")
    sync.add_argument("--date", type=date.fromisoformat, help="Force rescan of one specific UTC cohort")
    sync.add_argument("--state", default=r"D:\AutoML\Experience\honor-state.sqlite3" if os.name == "nt"
                      else "honor-state.sqlite3")
    sync.add_argument("--embed-model", default=os.getenv("EXPERIENCE_EMBED_MODEL", "embeddinggemma"))
    sync.add_argument("--classifier-model", default=os.getenv("EXPERIENCE_CLASSIFIER_MODEL", "embeddinggemma"))
    sync.add_argument("--classifier-thresholds", help="JSON file with calibrated per-topic thresholds")
    sync.add_argument("--classifier-batch", type=int, default=16, help="Article embeddings per Ollama request")
    sync.add_argument("--limit", type=int, default=8, help="Maximum papers per cycle")
    sync.add_argument("--llm-model", default=os.getenv("EXPERIENCE_LLM_MODEL", "qwen3.5:4b"))
    sync.add_argument("--max-passages", type=int, default=10)
    sync.add_argument("--budget-minutes", type=float, default=60)
    sync.add_argument("--num-ctx", type=int, default=4096, help="Ollama context tokens")
    sync.add_argument("--num-predict", type=int, default=800, help="Maximum extraction tokens per passage")
    sync.add_argument("--loop", action="store_true")
    sync.add_argument("--interval", type=int, default=300, help="Seconds between discovery cycles")
    history = sub.add_parser("embed-history", parents=[common], help="Embed a bounded batch from the host graph")
    history.add_argument("--model", required=True)
    history.add_argument("--limit", type=int, default=64, help="Maximum historical documents to embed")
    claim_history = sub.add_parser("embed-claims", parents=[common], help="Embed stored claims without Qwen analysis")
    claim_history.add_argument("--model", default=os.getenv("EXPERIENCE_EMBED_MODEL", "embeddinggemma"))
    claim_history.add_argument("--limit", type=int, default=256, help="Maximum missing claim vectors to store")
    deep = sub.add_parser("deepen", parents=[common], help="Read selected sections from a paper with local Ollama")
    deep.add_argument("arxiv_id")
    deep.add_argument("--llm-model", required=True)
    deep.add_argument("--markdown", help="Optional local text from the paper")
    deep.add_argument("--source-url")
    deep.add_argument("--max-passages", type=int, choices=range(1, 81), default=8, metavar="1..80")
    deep.add_argument("--num-ctx", type=int, default=4096)
    deep.add_argument("--num-predict", type=int, default=800)
    args = parser.parse_args(argv)
    args.server = args.server.rstrip("/")
    if not http_url(args.server) or not http_url(args.ollama):
        parser.error("Expected an HTTP(S) server and Ollama URL")
    token = os.getenv("EXPERIENCE_TOKEN")
    if not token:
        parser.error("Set EXPERIENCE_TOKEN to the graph server's shared ingest token")
    if args.command == "deepen":
        if not 512 <= args.num_ctx <= 32768 or not 64 <= args.num_predict <= 4096:
            parser.error("Expected --num-ctx 512..32768 and --num-predict 64..4096")
        return deepen(args, token)
    if args.command in ("embed-history", "embed-claims"):
        if args.limit < 1:
            parser.error("--limit must be positive")
        return embed_history(args, token)
    if not 1 <= args.days <= 365 or not 1 <= args.limit <= 10000 or args.interval < 1 or not 1 <= args.max_passages <= 80 or not 1 <= args.budget_minutes <= 1440:
        parser.error("Expected --days 1..365, --limit 1..10000 and a positive --interval")
    if not 512 <= args.num_ctx <= 32768 or not 64 <= args.num_predict <= 4096 or not 1 <= args.classifier_batch <= 128:
        parser.error("Expected --num-ctx 512..32768, --num-predict 64..4096, --classifier-batch 1..128")
    if args.date and args.loop:
        parser.error("Use --date for one backfill, followed by sync --loop for regular updates")
    db = open_state(args.state, args.server, args.embed_model,
                    sf.version(args.classifier_model,
                               sf.thresholds(args.classifier_thresholds, args.classifier_model)))
    stop, wakeup = threading.Event(), threading.Event()
    status = {"connection": "checking", "delivered": 0}
    sender = threading.Thread(target=delivery_loop,
                              args=(str(Path(args.state).expanduser()), args.server, token, stop, wakeup, status),
                              name="experience-delivery", daemon=True)
    sender.start()
    try:
        while True:
            try:
                errors, remaining = refresh(db, args, token, delivery_status=status, wakeup=wakeup)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                output(f"Sync interrupted; work is retained in {args.state}: {exc}", error=True)
                errors, remaining = 1, 0
            if not args.loop:
                return int(bool(errors))
            stop.wait(min(30, args.interval) if remaining and not errors else args.interval)
    finally:
        stop.set()
        wakeup.set()
        sender.join(timeout=6)
        db.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        raise SystemExit(str(error))
