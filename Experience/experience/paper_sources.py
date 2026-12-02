"""HF Daily Papers discovery and the public Papers with Code catalog (stdlib)."""

from __future__ import annotations

import json
import random
import re
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

HF = "https://huggingface.co/api"
PWC = "https://paperswithcode.co/api/v1"
LPWC = "https://linkedpaperswithcode.com/"
PAGE_SIZE = 50
ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-zA-Z][\w.-]*/\d{7})(?:v\d+)?\Z")
_last_catalog_request = 0.0


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, payload=None, *, token=None, plain=False, with_headers=False, timeout=45, retries=4):
    global _last_catalog_request
    if url.startswith(PWC + "/"):
        # A stalled catalog must not consume the whole per-paper analysis budget.
        timeout, retries = min(timeout, 12), min(retries, 2)
    headers = {"User-Agent": "Experience/1.0 (ML research index)", "Accept": "text/plain" if plain else "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    opener = build_opener(NoRedirect()).open if token else urlopen
    for attempt in range(retries):
        try:
            if url.startswith(PWC + "/"):
                wait = 1.05 - (time.monotonic() - _last_catalog_request)
                if wait > 0:
                    time.sleep(wait)
                _last_catalog_request = time.monotonic()
            with opener(Request(url, data, headers), timeout=timeout) as response:
                raw = response.read(12_000_001)
                if len(raw) > 12_000_000:
                    raise ValueError("Response exceeds 12 MB")
                body = raw.decode("utf-8") if plain else json.loads(raw)
                return (body, response.headers) if with_headers else body
        except HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt == retries - 1:
                raise
            retry = exc.headers.get("Retry-After", "0")
            if retry.isdigit() and int(retry) > (5 if url.startswith(PWC + "/") else 120):
                raise  # Persisted work is eligible for a later cycle.
            delay = int(retry) if retry.isdigit() else 0
        except (URLError, TimeoutError, ConnectionError, HTTPException) as exc:
            if attempt == retries - 1:
                raise OSError(f"Request to {urlparse(url).hostname} failed: {exc}") from exc
            delay = 0
        time.sleep(max(delay, 2 ** attempt) + random.random())


def base_id(identifier):
    if not isinstance(identifier, str) or not ID.fullmatch(identifier):
        raise ValueError(f"Invalid arXiv identifier: {identifier!r}")
    return re.sub(r"v\d+$", "", identifier)


def daily_records(day, get=request):
    """Adapted from PWC backend/utils/hf_daily_papers.py, Apache-2.0."""
    rows = {}
    page = 0
    while True:
        query = urlencode({"date": day, "p": page, "limit": PAGE_SIZE, "sort": "publishedAt"})
        try:
            items = get(f"{HF}/daily_papers?{query}")
        except HTTPError as exc:
            if page == 0 and exc.code == 400:
                return []
            raise
        if not isinstance(items, list):
            raise ValueError("HF daily cohort is not a list")
        fresh = 0
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("paper"), dict):
                continue
            paper = item.get("paper") or {}
            if not paper.get("id"):
                continue
            try:
                identifier = base_id(paper["id"])
            except ValueError:
                continue
            if identifier not in rows:
                rows[identifier] = paper
                fresh += 1
        if len(items) < PAGE_SIZE:
            return list(rows.values())
        if not fresh:
            raise ValueError(f"HF returned a repeated full page for {day}")
        page += 1


def http_url(value):
    if isinstance(value, str) and not any(c.isspace() for c in value):
        parsed = urlparse(value)
        if parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username and not parsed.password:
            return value
    return None


def relation(predicate, target, label, kind, source):
    full_predicate = predicate if "://" in predicate else LPWC + "property/" + predicate
    return {"predicate": full_predicate, "target": target,
            "label": label, "kind": kind, "source": source}


def repo_relation(url, source, official=False):
    if not http_url(url):
        return None
    parsed = urlparse(url)
    parts = parsed.path.strip("/").split("/")
    if parsed.hostname != "github.com" or len(parts) != 2 or not all(re.fullmatch(r"[\w.-]+", p) for p in parts):
        return None
    slug = "/".join(parts).removesuffix(".git")
    edge = relation("hasOfficialRepository" if official else "hasRepository",
                    LPWC + "repository/github.com/" + slug.lower(), slug, "repository", source)
    edge["url"] = "https://github.com/" + slug
    return edge


def taxonomy_relation(item, kind, predicate, source):
    label = item.get("name")
    slug = item.get("slug")
    if not label or not slug:
        return None
    slug_url = quote(str(slug), safe="-._")
    edge = relation(predicate, LPWC + kind + "/" + slug_url, label, kind, source)
    if kind in ("task", "dataset"):
        route = "tasks" if kind == "task" else "datasets"
        edge["url"] = f"{PWC}/{route}/{slug_url}"
    return edge


def paper_record(hf):
    raw_id = hf.get("id")
    identifier = base_id(raw_id)
    source = f"{HF}/papers/{quote(identifier, safe='/')}"
    if not hf.get("title"):
        raise ValueError(f"Missing title for {identifier}")
    links = []
    if repo := repo_relation(hf.get("githubRepo"), source):
        links.append(repo)
    if project := http_url(hf.get("projectPage")):
        links.append(relation("http://xmlns.com/foaf/0.1/page", project, project, "website", source))
    authors = [a["name"] for a in hf.get("authors") or [] if isinstance(a, dict) and a.get("name")]
    return {"arxiv_id": raw_id, "title": hf["title"].strip(), "abstract": (hf.get("summary") or "").strip(),
            "published": (hf.get("publishedAt") or "")[:10], "url": "https://arxiv.org/abs/" + raw_id,
            "authors": authors, "source": source, "relations": links, "evaluations": [], "claims": []}


def catalog_details(record, get=request):
    """Augment one record with its PWC paper detail and every evaluation page."""
    started = time.monotonic()
    identifier = base_id(record["arxiv_id"])
    locator = f"{PWC}/papers/{quote(identifier, safe='')}?include_resources=true"
    try:
        data = get(locator)
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    if base_id(data.get("arxiv_id")) != identifier or not str(data.get("id", "")).isdigit():
        raise ValueError("PWC detail returned a different paper or a missing numeric ID")
    for key, kind, pred in (("methods", "method", "hasMethod"), ("tasks", "task", "hasTask")):
        for item in data.get(key) or []:
            if edge := taxonomy_relation(item, kind, pred, locator):
                record["relations"].append(edge)
    for item in data.get("repositories") or []:
        if edge := repo_relation(item.get("url"), locator, item.get("is_official") is True):
            record["relations"].append(edge)
    for item in data.get("project_pages") or []:
        if url := http_url(item.get("url")):
            record["relations"].append(relation("http://xmlns.com/foaf/0.1/page", url, url, "website", locator))
    page = 1
    while page:
        if time.monotonic() - started > 45:
            raise TimeoutError("PWC catalog exceeded its 45 second budget")
        query = urlencode({"paper_id": data["id"], "page_size": 100, "page": page})
        response = get(f"{PWC}/evaluations/?{query}")
        for item in response["results"]:
            if str(item["paper_id"]) != str(data["id"]):
                raise ValueError("PWC evaluation returned a different paper")
            source = f"{PWC}/evaluations/{item['id']}"
            for kind, pred in (("dataset", "usesDataset"), ("task", "hasTask")):
                ref = {"name": item.get(kind + "_name"), "slug": item.get(kind + "_slug")}
                if edge := taxonomy_relation(ref, kind, pred, source):
                    record["relations"].append(edge)
            for metric, value in item["metrics"].items():
                if value is None or not str(value).strip():
                    continue
                evaluation = {"id": str(item["id"]), "source": source, "metric": str(metric), "value": str(value),
                              "task": item.get("task_name") or f"PWC task {item['task_id']}",
                              "dataset": item.get("dataset_name") or f"PWC dataset {item['dataset_id']}"}
                for src, dst in (("model_name", "model"), ("methodology", "methodology"), ("harness", "harness"),
                                 ("uses_additional_data", "uses_additional_data")):
                    if item.get(src) is not None:
                        evaluation[dst] = item[src]
                if url := (http_url(item.get("source_url")) or http_url(item.get("external_source_url"))):
                    evaluation["reported_source"] = url
                record["evaluations"].append(evaluation)
        next_page = response["next_page"]
        if next_page is not None and (not isinstance(next_page, int) or next_page <= page):
            raise ValueError("Invalid next evaluation page")
        page = next_page
    return True
