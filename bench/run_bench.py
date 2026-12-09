"""Lance le benchmark et écrit les résultats dans `bench/results/`.

Exemples :
    uv run python bench/run_bench.py                         # moteurs rules et fake, + temps
    uv run python bench/run_bench.py --engine rules --no-timing
    uv run python bench/run_bench.py --engine gemini         # vrai LLM (clé requise)

Les PR GitHub (pièges dask) demandent GITHUB_TOKEN ; les réponses sont mises en
cache dans `.cache/` pour que les runs soient reproductibles.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
from pathlib import Path

from reviewer.benchmark import (
    evaluate,
    load_cases,
    outcomes_to_json,
    scores_of,
    scores_table,
    timing_study,
)
from reviewer.cache import DiskCache
from reviewer.fetch import GitHubClient

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"


async def main(args: argparse.Namespace) -> None:
    cases = load_cases(ROOT / "labels")
    if args.only:
        cases = [c for c in cases if c.id in args.only]
    stamp = dt.date.today().isoformat()
    RESULTS.mkdir(exist_ok=True)
    md: list[str] = [f"# Résultats du benchmark — {stamp}", ""]
    md.append(
        f"{len(cases)} PR, {sum(len(c.labels) for c in cases)} étiquettes, "
        f"tolérance ± {args.tolerance} lignes, concurrence {args.concurrency}."
    )

    async with GitHubClient(cache=DiskCache(args.cache_dir, "github")) as gh:
        for engine in args.engine:
            outcomes = await evaluate(
                cases,
                ROOT,
                engine,
                concurrency=args.concurrency,
                tolerance=args.tolerance,
                github=gh,
                cache=DiskCache(args.cache_dir, "llm"),
            )
            (RESULTS / f"{stamp}-{engine}.json").write_text(
                outcomes_to_json(engine, outcomes), encoding="utf-8"
            )
            scores = scores_of(outcomes)
            md += ["", f"## Moteur `{engine}`", ""]
            md += [*scores_table(scores["global"], "Global"), ""]
            md += [*scores_table(scores["catégorie"], "Catégorie"), ""]
            md += [*scores_table(scores["langage"], "Langage"), ""]
            md += ["| PR | VP | FP | FN | Durée |", "|---|---|---|---|---|"]
            md += [
                f"| {o.case_id} | {len(o.matches)} | {len(o.false_positives)} | "
                f"{len(o.false_negatives)} | {o.duration_s:.1f} s |"
                for o in outcomes
            ]
            g = scores["global"]["tout"]
            print(
                f"{engine:>8} : VP {g.tp}  FP {g.fp}  FN {g.fn}  "
                f"P {g.precision}  R {g.recall}  F1 {g.f1}"
            )

        if args.timing:
            big = [c for c in cases if c.id in args.timing_cases]
            points = await timing_study(
                big, ROOT, levels=args.levels, latency=args.latency, github=gh
            )
            (RESULTS / f"{stamp}-timing.json").write_text(
                json.dumps([p.model_dump() | {"speedup": p.speedup} for p in points], indent=2),
                encoding="utf-8",
            )
            md += [
                "",
                f"## Séquentiel vs parallèle (faux LLM, latence {args.latency} s par appel)",
                "",
                "| PR | Morceaux | Concurrence | Durée murale | Somme des durées | Accélération |",
                "|---|---|---|---|---|---|",
            ]
            md += [
                f"| {p.case_id} | {p.chunks} | {p.concurrency} | {p.wall_s:.2f} s | "
                f"{p.sum_s:.2f} s | ×{p.speedup:.2f} |"
                for p in points
            ]
            for p in points:
                print(f"  temps {p.case_id} c={p.concurrency} : {p.wall_s:.2f}s, ×{p.speedup:.2f}")

    out = RESULTS / f"{stamp}.md"
    out.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"Résultats : {out.relative_to(ROOT.parent)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--engine", action="append", help="moteur (répétable) ; défaut : rules et fake"
    )
    parser.add_argument("--only", action="append", help="limiter à ces cas (répétable)")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--tolerance", type=int, default=3)
    parser.add_argument("--timing", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--timing-cases", nargs="+", default=["dask-12800", "dask-12797"])
    parser.add_argument("--levels", nargs="+", type=int, default=[1, 3, 6])
    parser.add_argument("--latency", type=float, default=0.4)
    parser.add_argument("--cache-dir", default=".cache")
    arguments = parser.parse_args()
    arguments.engine = arguments.engine or ["rules", "fake"]
    logging.basicConfig(level=logging.ERROR)
    asyncio.run(main(arguments))
