"""Recalibrate topic cutoffs against a labeled snapshot of existing Experience papers.

Run: python -m experience.calibrate_filter --ollama http://127.0.0.1:11434
"""

import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen

from .semantic_filter import DEFAULT_THRESHOLDS, PROFILES, TOPICS, input_text, normalize, profile_texts, scores


def embed(texts, model, ollama):
    result = []
    for offset in range(0, len(texts), 16):
        payload = json.dumps({"model": model, "input": texts[offset:offset + 16]}).encode()
        request = Request(ollama.rstrip("/") + "/api/embed", payload,
                          {"Content-Type": "application/json"})
        with urlopen(request, timeout=300) as response:
            batch = json.load(response)["embeddings"]
        if len(batch) != len(texts[offset:offset + 16]):
            raise ValueError("Embedding count mismatch")
        result.extend(map(normalize, batch))
    return result


def calibrate(sample, vectors, profile_vectors):
    scored = [scores(vector, profile_vectors) for vector in vectors]
    cutoffs, report = {}, {}
    for index, topic in enumerate(TOPICS):
        points = sorted(set(item[topic] for item in scored))
        candidates = [points[0] - 0.000001] + [(a + b) / 2 for a, b in zip(points, points[1:])] + [points[-1] + 0.000001]
        # A globally irrelevant paper spends scarce Honor compute on a full read;
        # a useful paper assigned an extra topic is less costly.
        def result(cutoff):
            tp = fp = fn = tn = 0
            for article, item in zip(sample, scored):
                truth = index in article["topics"]
                predicted = item[topic] >= cutoff
                tp += truth and predicted
                fp += not truth and predicted
                fn += truth and not predicted
                tn += not truth and not predicted
            return int(tp), int(fp), int(fn), int(tn)
        def loss(value):
            irrelevant_fp = sum(not article["topics"] and item[topic] >= value
                                for article, item in zip(sample, scored))
            _, fp, fn, _ = result(value)
            return (3 * irrelevant_fp + (fp - irrelevant_fp) + fn, fn, value)
        cutoff = min(candidates, key=loss)
        tp, fp, fn, tn = result(cutoff)
        cutoffs[topic] = round(cutoff, 6)
        report[topic] = {"positive": tp + fn, "negative": fp + tn, "tp": tp, "fp": fp,
                         "fn": fn, "tn": tn, "threshold": cutoffs[topic]}
    accepted = [any(item[topic] >= cutoffs[topic] for topic in TOPICS) for item in scored]
    report["overall"] = {
        "papers": len(sample), "relevant": sum(bool(item["topics"]) for item in sample),
        "irrelevant": sum(not item["topics"] for item in sample),
        "accepted_relevant": sum(bool(article["topics"]) and flag for article, flag in zip(sample, accepted)),
        "accepted_irrelevant": sum(not article["topics"] and flag for article, flag in zip(sample, accepted)),
        "evaluation": "in-sample; review cutoffs with new manually labeled papers before interpreting as generalization",
    }
    return cutoffs, report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ollama", default="http://127.0.0.1:11434")
    parser.add_argument("--model", default="embeddinggemma")
    parser.add_argument("--sample", type=Path, default=Path(__file__).with_name("calibration_sample.json"))
    parser.add_argument("--output", type=Path, default=DEFAULT_THRESHOLDS)
    args = parser.parse_args(argv)
    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    texts = profile_texts() + [input_text(item["title"], item["abstract"]) for item in sample]
    vectors = embed(texts, args.model, args.ollama)
    cutoffs, report = calibrate(sample, vectors[len(profile_texts()):], vectors[:len(profile_texts())])
    args.output.write_text(json.dumps({"model": args.model, "thresholds": cutoffs,
                                       "calibration": report}, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
