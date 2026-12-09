#!/usr/bin/env python3
"""Run the benchmark: review quality against the labels, and parallel scaling.

    python bench/run_bench.py                       # offline fake model
    REVIEWER_ENDPOINTS=... python bench/run_bench.py  # a real model

Each case is replayed from `bench/raw/cases/*.json` at the revision the human
reviewer saw, so no GitHub call is made and the inputs cannot drift. With the
LLM cache warm, a second run makes no model call either.

Writes bench/results.json and bench/REPORT.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE.parent))

from bench.scoring import (  # noqa: E402
    CATEGORIES,
    Label,
    Predicted,
    Score,
    score,
    score_by_category,
)
from reviewer.cache import DiskCache  # noqa: E402
from reviewer.fetch import parse_hunks  # noqa: E402
from reviewer.judge import Judge, JudgeConfig  # noqa: E402
from reviewer.llm import build_client, build_provider_name, describe_provider  # noqa: E402
from reviewer.models import ChangedFile, PRRef, PullRequest  # noqa: E402
from reviewer.orchestrator import Orchestrator, OrchestratorConfig  # noqa: E402

CASES = HERE / "raw" / "cases"
LABELS = HERE / "labels"
CONCURRENCIES = (1, 3, 6)
# Larger than any line number in the corpus, so a shifted oracle cannot land on
# any label at all.
FAR_OFFSET = 100_000


@dataclass
class CaseResult:
    pr: int
    title: str
    labels: list[Label]
    predictions: list[Predicted]
    unreachable_labels: list[Label] = field(default_factory=list)
    reviewed_chunks: int = 0
    failures: int = 0
    raw_findings: int = 0
    review_s: float = 0.0


def load_case(number: int) -> tuple[PullRequest, dict[str, Any]]:
    """Rebuild the reviewed revision as a PullRequest, offline."""
    case = json.loads((CASES / f"{number}.json").read_text(encoding="utf-8"))
    files = tuple(
        ChangedFile(
            filename=f["filename"], status=f.get("status") or "modified",
            additions=int(f.get("additions") or 0),
            deletions=int(f.get("deletions") or 0),
            patch=f.get("patch"), hunks=parse_hunks(f.get("patch")),
        )
        for f in case["files"] if f.get("patch")
    )
    pr = PullRequest(
        ref=PRRef(owner=case["repo"].split("/")[0],
                  repo=case["repo"].split("/")[1], number=number),
        title=case["title"], body=case.get("body", ""),
        head_sha=case["reviewed_sha"], base_sha=case["base_sha"], files=files,
    )
    return pr, case


def load_labels(number: int) -> list[Label]:
    payload = json.loads((LABELS / f"{number}.json").read_text(encoding="utf-8"))
    return [Label.from_dict(row) for row in payload["expected"]]


def unreachable(labels: list[Label], pr: PullRequest) -> list[Label]:
    """Labels no reviewer could ever hit, because the diff adds no such line.

    Reported rather than quietly dropped: an unreachable label caps recall for a
    reason that has nothing to do with the reviewer's quality.
    """
    added: dict[str, frozenset[int]] = {
        f.filename: f.added_line_numbers for f in pr.files
    }
    out: list[Label] = []
    for label in labels:
        lines = added.get(label.file, frozenset())
        window = range(label.line_start - 3, label.line_end + 4)
        if not any(line in lines for line in window):
            out.append(label)
    return out


async def review_case(number: int, *, concurrency: int, min_confidence: float,
                      cache: DiskCache, model: str | None) -> CaseResult:
    pr, case = load_case(number)
    labels = load_labels(number)
    client = build_client(model=model, cache=cache)
    try:
        started = time.perf_counter()
        orchestration = await Orchestrator(
            client, config=OrchestratorConfig(concurrency=concurrency),
        ).run(pr)
        judgement = await Judge(
            client, config=JudgeConfig(min_confidence=min_confidence),
        ).judge(orchestration.findings, chunks=orchestration.chunks)
        elapsed = time.perf_counter() - started
    finally:
        await client.aclose()

    predictions = [
        Predicted(file=f.file, line_start=f.line_start, line_end=f.line_end,
                  category=f.category, confidence=f.confidence, title=f.title)
        for f in judgement.findings
    ]
    return CaseResult(
        pr=number, title=case["title"], labels=labels, predictions=predictions,
        unreachable_labels=unreachable(labels, pr),
        reviewed_chunks=orchestration.reviewed_chunks,
        failures=len(orchestration.failures),
        raw_findings=judgement.raw_count, review_s=elapsed,
    )


async def run_quality(numbers: list[int], *, concurrency: int,
                      min_confidence: float, cache: DiskCache,
                      model: str | None) -> tuple[list[CaseResult], Score,
                                                  dict[str, Score]]:
    results: list[CaseResult] = []
    for number in numbers:
        result = await review_case(number, concurrency=concurrency,
                                   min_confidence=min_confidence, cache=cache,
                                   model=model)
        results.append(result)
        print(f"  #{result.pr}: {len(result.predictions)} published / "
              f"{result.raw_findings} raw, {len(result.labels)} label(s), "
              f"{result.failures} failure(s)", file=sys.stderr)

    all_labels = [lab for r in results for lab in r.labels]
    all_predictions = [p for r in results for p in r.predictions]
    return (results, score(all_labels, all_predictions),
            score_by_category(all_labels, all_predictions))


async def run_scaling(numbers: list[int], *, model: str | None, repeats: int,
                      fake_latency: float) -> list[dict[str, Any]]:
    """Wall clock for the whole corpus at each concurrency level.

    The corpus is reviewed end to end at each level, which is what the brief
    asks for: a sequential baseline and the speedup over it.

    The cache is **disabled** here on purpose. A warm cache answers from disk in
    microseconds, so the table would measure file reads rather than the
    scheduler. With the offline model, `fake_latency` stands in for the call
    cost; against a real provider the real latency applies and the cache is
    still bypassed so every level does the same work.
    """
    cache = DiskCache(enabled=False)
    rows: list[dict[str, Any]] = []
    baseline: float | None = None
    for concurrency in CONCURRENCIES:
        walls: list[float] = []
        overlaps: list[int] = []
        for _ in range(max(1, repeats)):
            started = time.perf_counter()
            peak = 0
            for number in numbers:
                pr, _ = load_case(number)
                client = build_client(model=model, cache=cache,
                                      fake_latency=fake_latency)
                try:
                    orchestration = await Orchestrator(
                        client, config=OrchestratorConfig(
                            concurrency=concurrency,
                            sequential=concurrency == 1),
                    ).run(pr)
                finally:
                    await client.aclose()
                peak = max(peak, orchestration.timings.peak_overlap)
            walls.append(time.perf_counter() - started)
            overlaps.append(peak)
        wall = statistics.median(walls)
        if baseline is None:
            baseline = wall
        rows.append({
            "concurrency": concurrency,
            "mode": "sequential" if concurrency == 1 else "parallel",
            "wall_clock_s": round(wall, 3),
            "stdev_s": round(statistics.stdev(walls), 3) if len(walls) > 1 else 0.0,
            "speedup": round(baseline / wall, 3) if wall else 0.0,
            "efficiency": round((baseline / wall) / concurrency, 3) if wall else 0.0,
            "peak_overlap": max(overlaps),
            "repeats": len(walls),
        })
        print(f"  concurrency {concurrency}: {wall:.2f}s "
              f"(speedup {rows[-1]['speedup']:.2f}x, peak overlap "
              f"{rows[-1]['peak_overlap']})", file=sys.stderr)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-confidence", type=float, default=0.6)
    parser.add_argument("--concurrency", type=int, default=3,
                        help="concurrency for the quality run")
    parser.add_argument("--repeats", type=int, default=1,
                        help="repeats per level in the scaling run; median reported")
    parser.add_argument("--model", default=None)
    parser.add_argument("--skip-scaling", action="store_true")
    parser.add_argument("--fake-latency", type=float, default=0.10,
                        help="simulated per-call latency for the offline model, "
                             "so the scaling table measures the scheduler")
    parser.add_argument("--self-check", action="store_true",
                        help="validate the scorer against synthetic oracles "
                             "instead of reviewing; proves the metric, not a model")
    parser.add_argument("--cases", default=None,
                        help="comma-separated PR numbers; default: all labelled")
    args = parser.parse_args(argv)

    numbers = (
        [int(n) for n in args.cases.split(",")] if args.cases
        else sorted(int(p.stem) for p in LABELS.glob("*.json"))
    )
    cache = DiskCache(os.environ.get("REVIEWER_CACHE_DIR") or HERE / "raw" / "cache")
    provider = build_provider_name()

    if args.self_check:
        report = self_check(numbers)
        print(json.dumps(report, indent=2))
        (HERE / "self_check.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return 0 if report["ok"] else 1

    print(f"provider: {describe_provider()}", file=sys.stderr)
    print(f"{len(numbers)} case(s), threshold {args.min_confidence}, "
          f"concurrency {args.concurrency}\n", file=sys.stderr)

    results, overall, by_category = asyncio.run(run_quality(
        numbers, concurrency=args.concurrency,
        min_confidence=args.min_confidence, cache=cache, model=args.model))

    scaling: list[dict[str, Any]] = []
    if not args.skip_scaling:
        print("\nscaling:", file=sys.stderr)
        scaling = asyncio.run(run_scaling(
            numbers, model=args.model, repeats=args.repeats,
            fake_latency=args.fake_latency))

    payload = {
        "provider": provider,
        "fake_latency_s": args.fake_latency,
        "provider_detail": describe_provider(),
        "model": args.model or os.environ.get("REVIEWER_MODEL") or "",
        "min_confidence": args.min_confidence,
        "concurrency": args.concurrency,
        "cases": len(numbers),
        "labels_total": sum(len(r.labels) for r in results),
        "unreachable_labels": sum(len(r.unreachable_labels) for r in results),
        "predictions_total": sum(len(r.predictions) for r in results),
        "reviewer_failures": sum(r.failures for r in results),
        "overall": overall.to_dict(),
        "by_category": {k: v.to_dict() for k, v in by_category.items()},
        "per_case": [
            {"pr": r.pr, "title": r.title, "labels": len(r.labels),
             "predictions": len(r.predictions), "raw": r.raw_findings,
             "failures": r.failures, "chunks": r.reviewed_chunks,
             "unreachable_labels": [lab.where for lab in r.unreachable_labels],
             "score": score(r.labels, r.predictions, name=str(r.pr)).to_dict()}
            for r in results
        ],
        "scaling": scaling,
    }
    (HERE / "results.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nwrote {HERE / 'results.json'}", file=sys.stderr)

    print(f"\noverall: P={overall.precision:.3f} R={overall.recall:.3f} "
          f"F1={overall.f1:.3f}  (tp={overall.tp} fp={overall.fp} fn={overall.fn})")
    for name in CATEGORIES:
        s = by_category[name]
        print(f"  {name:<6} P={s.precision:.3f} R={s.recall:.3f} F1={s.f1:.3f} "
              f"support={s.support}")
    return 0



# --------------------------------------------------------------------------- #
# Scorer self-check
# --------------------------------------------------------------------------- #

def self_check(numbers: list[int]) -> dict[str, Any]:
    """Score synthetic oracles against the real labels.

    This validates the measurement, not a model: with no provider configured the
    quality table is all zeros, which says nothing about whether the scorer is
    correct. Three oracles with known answers do:

      * `perfect`   -- one finding exactly on each label: P = R = F1 = 1.
      * `shifted`   -- every finding three lines off: still inside the +/-3
                       tolerance, so the result must be unchanged.
      * `far_off`   -- every finding moved far beyond any line in the corpus,
                       so nothing can match: every label is missed and every
                       finding is spurious. The offset has to clear *every*
                       label in the same file and category, not just its own:
                       a small shift makes a finding land on a neighbouring
                       label (bug 3889 shifted by 7 falls within tolerance of
                       bug 3893), which is the rule behaving correctly.
      * `noisy`     -- the perfect set plus one spurious finding per case:
                       recall stays 1 while precision drops by a known amount.

    If any of these disagrees with its expected value, the benchmark's numbers
    cannot be trusted and the run says so.
    """
    all_labels: list[Label] = []
    oracles: dict[str, list[Predicted]] = {
        "perfect": [], "shifted": [], "far_off": [], "noisy": [],
    }
    for number in numbers:
        labels = load_labels(number)
        all_labels.extend(labels)
        for label in labels:
            base = {"file": label.file, "category": label.category,
                    "confidence": 0.9, "title": label.note[:40]}
            oracles["perfect"].append(
                Predicted(line_start=label.line_start, line_end=label.line_end, **base))
            oracles["shifted"].append(
                Predicted(line_start=label.line_start + 3,
                          line_end=label.line_end + 3, **base))
            oracles["far_off"].append(
                Predicted(line_start=label.line_start + FAR_OFFSET,
                          line_end=label.line_end + FAR_OFFSET, **base))
            oracles["noisy"].append(
                Predicted(line_start=label.line_start, line_end=label.line_end, **base))
        if labels:
            # One spurious finding per case, far from any label.
            oracles["noisy"].append(Predicted(
                file=labels[0].file, line_start=90000, line_end=90000,
                category=labels[0].category, confidence=0.9, title="spurious"))

    expectations = {
        "perfect": (1.0, 1.0),
        "shifted": (1.0, 1.0),
        "far_off": (0.0, 0.0),
    }
    report: dict[str, Any] = {"labels": len(all_labels), "oracles": {}, "ok": True}
    for name, predictions in oracles.items():
        result = score(all_labels, predictions, name=name)
        row = result.to_dict()
        row.pop("missed", None)
        row.pop("spurious", None)
        if name in expectations:
            want_p, want_r = expectations[name]
            row["expected_precision"] = want_p
            row["expected_recall"] = want_r
            row["as_expected"] = (abs(result.precision - want_p) < 1e-9
                                  and abs(result.recall - want_r) < 1e-9)
            report["ok"] = report["ok"] and row["as_expected"]
        report["oracles"][name] = row
    return report

if __name__ == "__main__":
    raise SystemExit(main())
