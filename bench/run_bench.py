"""Benchmark : qualité (P/R/F1) sur les cas étiquetés, et accélération du parallélisme.

Usage :
    uv run python bench/run_bench.py                         # fournisseur mock (gratuit)
    uv run python bench/run_bench.py --provider anthropic    # Claude : coûte des tokens
    uv run python bench/run_bench.py --provider ollama --model qwen3.5:9b \
        --judge-model qwen4:35b-a3b                          # local : gratuit, sur GPU

Qualité : chaque cas de ``bench/labels`` est construit (bugs injectés dans une copie de
``targets/``) puis revu ; on compare (a) les constats bruts des reviewers et (b) la sortie
du juge, aux étiquettes. Temps : une PR réelle à plusieurs fichiers est revue avec une
concurrence de 1, 3 et 6, avec une latence LLM simulée (``--mock-latency``) pour mesurer
l'orchestration sans payer de tokens, sauf si ``--real-timing``.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import re
import sys
import time
import uuid
from collections.abc import Sequence
from contextlib import AsyncExitStack
from pathlib import Path

from reviewer import PROMPT_VERSION
from reviewer.evaluation import CATEGORIES, Score, build_case, dump_json, load_cases, score
from reviewer.fetch import GitHubSource, LocalSource, RepoSource
from reviewer.llm import LLMClient, LLMMessage, LLMResult, make_llm
from reviewer.mock import heuristic_llm
from reviewer.pipeline import review
from reviewer.tools import mcp_code_tools

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench"


def get_llm(
    provider: str, model: str | None, latency: float = 0.0, use_cache: bool = True
) -> LLMClient:
    if provider == "mock":
        return heuristic_llm(latency=latency)
    return make_llm(provider, model, use_cache=use_cache)


async def quality(args: argparse.Namespace) -> dict[str, object]:
    cases = load_cases(BENCH / "labels")
    llm = get_llm(args.provider, args.model)
    judge_llm = (
        get_llm(args.judge_provider or args.provider, args.judge_model or args.model)
        if args.judge_provider or args.judge_model
        else None
    )
    raw_total, judged_total = Score(), Score()
    by_split: dict[str, list[Score]] = {}
    per_case = []
    tokens = [0, 0]
    for case in cases:
        if args.cases and case.id not in args.cases:
            continue
        if args.split and case.split != args.split:
            continue
        built = build_case(case, ROOT / "targets", BENCH / ".work")
        t0 = time.perf_counter()
        async with AsyncExitStack() as stack:
            tools = (
                await stack.enter_async_context(mcp_code_tools(built.repo_dir))
                if args.mcp_tools
                else None
            )
            report = await review(
                LocalSource(built.diff_path, built.repo_dir, case.title),
                llm,
                concurrency=args.concurrency,
                min_confidence=args.min_confidence,
                judge_llm=judge_llm,
                timeout=args.timeout,
                judge_context=args.judge_context,
                judge_mode=args.judge_mode,
                tools=tools,
            )
        elapsed = time.perf_counter() - t0
        raw = [*report.findings, *(d.finding for d in report.dropped)]
        s_raw, s_judged = score(raw, built.labels), score(report.findings, built.labels)
        raw_total.add(s_raw)
        judged_total.add(s_judged)
        split_scores = by_split.setdefault(case.split, [Score(), Score()])
        split_scores[0].add(s_raw)
        split_scores[1].add(s_judged)
        tokens[0] += report.stats.input_tokens
        tokens[1] += report.stats.output_tokens
        per_case.append(
            {
                "id": case.id,
                "split": case.split,
                "labels": len(built.labels),
                "raw_findings": len(raw),
                "final_findings": len(report.findings),
                "reviewers": s_raw.to_dict(),
                "reviewers_plus_judge": s_judged.to_dict(),
                "review_s": round(elapsed, 2),
                "tasks_failed": report.stats.tasks_failed,
                "warnings": report.warnings,
                "findings": [f.model_dump() for f in report.findings],
            }
        )
        print(
            f"  {case.id:16} étiquettes={len(built.labels)} bruts={len(raw)} "
            f"publiés={len(report.findings)} TP(juge)={s_judged.tp} ({elapsed:.0f}s)",
            file=sys.stderr,
        )
    return {
        "cases": len(per_case),
        "reviewers": raw_total.to_dict(),
        "reviewers_plus_judge": judged_total.to_dict(),
        "by_split": {
            k: {
                "cases": sum(1 for c in per_case if c["split"] == k),
                "reviewers": v[0].to_dict(),
                "reviewers_plus_judge": v[1].to_dict(),
            }
            for k, v in sorted(by_split.items())
        },
        "tokens": tokens,
        "per_case": per_case,
    }


class FreshPrefixLLM:
    """Préfixe unique par niveau de concurrence : empêche un serveur local (Ollama) de
    réutiliser le cache de prompts du niveau précédent, ce qui fausserait la mesure."""

    def __init__(self, inner: LLMClient, tag: str) -> None:
        self.inner, self.tag, self.model = inner, tag, inner.model

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult:
        return await self.inner.complete(f"[mesure {self.tag}]\n{system}", messages, max_tokens)


async def timing(args: argparse.Namespace) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for c in args.levels:
        llm: LLMClient
        if args.real_timing:
            inner = get_llm(args.provider, args.model, use_cache=False)
            # Échauffement : le chargement du modèle ne doit pas compter dans la mesure.
            await inner.complete("Réponds {}.", [{"role": "user", "content": "{}"}], 8)
            llm = FreshPrefixLLM(inner, f"{c}-{uuid.uuid4().hex[:8]}")
        else:
            llm = heuristic_llm(latency=args.mock_latency)
        source: RepoSource = GitHubSource(args.timing_pr)
        try:
            report = await review(source, llm, concurrency=c, use_judge_llm=False)
        finally:
            if isinstance(source, GitHubSource):
                await source.client.aclose()
        rows.append(
            {
                "concurrency": c,
                "tasks": report.stats.tasks,
                "review_s": report.timings.review_s,
                "sum_task_s": report.timings.sum_task_s,
            }
        )
        print(
            f"  concurrence {c} : {report.stats.tasks} tâches, revue "
            f"{report.timings.review_s:.2f}s",
            file=sys.stderr,
        )
    base = float(rows[0]["review_s"])  # type: ignore[arg-type]
    for r in rows:
        r["speedup"] = round(base / float(r["review_s"]), 2)  # type: ignore[arg-type]
    return rows


def markdown(result: dict[str, object]) -> str:
    q = result["quality"]
    assert isinstance(q, dict)
    lines = [
        f"# Résultats du benchmark ({result['date']}, fournisseur `{result['provider']}`, "
        f"modèle `{result['model']}`, juge `{result.get('judge_model', 'même modèle')}`)",
        "",
        f"{q['cases']} cas, seuil de confiance {result['min_confidence']}.",
        "",
        "| Configuration | TP | FP | FN | Précision | Rappel | F1 |",
        "|---|---|---|---|---|---|---|",
    ]
    for key, label in (
        ("reviewers", "Reviewers seuls"),
        ("reviewers_plus_judge", "Reviewers + juge"),
    ):
        s = q[key]
        lines.append(
            f"| {label} | {s['tp']} | {s['fp']} | {s['fn']} | {s['precision']:.2f} | "
            f"{s['recall']:.2f} | {s['f1']:.2f} |"
        )
    splits = q.get("by_split") or {}
    if splits:
        lines += [
            "",
            "Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :",
            "",
            "| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for name, sp in splits.items():
            for key, label in (("reviewers", "seuls"), ("reviewers_plus_judge", "+ juge")):
                s = sp[key]
                lines.append(
                    f"| {name} | {sp['cases']} | {label} | {s['tp']} | {s['fp']} | {s['fn']} | "
                    f"{s['precision']:.2f} | {s['recall']:.2f} | {s['f1']:.2f} |"
                )
    lines += [
        "",
        "Par catégorie (reviewers + juge) :",
        "",
        "| Catégorie | TP | FP | FN | Précision | Rappel | F1 |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in CATEGORIES:
        s = q["reviewers_plus_judge"]["by_category"][c]
        lines.append(
            f"| {c} | {s['tp']} | {s['fp']} | {s['fn']} | {s['precision']:.2f} | "
            f"{s['recall']:.2f} | {s['f1']:.2f} |"
        )
    t = result.get("timing")
    if t:
        lines += [
            "",
            f"Temps sur {result['timing_pr']} ({result['timing_mode']}) :",
            "",
            "| Concurrence | Tâches | Revue (s) | Accélération |",
            "|---|---|---|---|",
        ]
        assert isinstance(t, list)
        lines += [
            f"| {r['concurrency']} | {r['tasks']} | {r['review_s']:.2f} | ×{r['speedup']:.2f} |"
            for r in t
        ]
    return "\n".join(lines) + "\n"


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    providers = ["mock", "anthropic", "openai", "ollama"]
    p.add_argument("--provider", default="mock", choices=providers)
    p.add_argument("--model", default=None)
    p.add_argument("--judge-provider", default=None, choices=providers)
    p.add_argument("--judge-model", default=None, help="modèle du juge (défaut : --model)")
    p.add_argument("--judge-context", action="store_true", help="extrait du fichier pour le juge")
    p.add_argument("--judge-mode", choices=["filtre", "moyenne"], default="filtre")
    p.add_argument(
        "--mcp-tools", action="store_true", help="outils des reviewers via le serveur MCP"
    )
    p.add_argument("--timeout", type=float, default=600.0, help="délai par appel LLM (s)")
    p.add_argument("--split", choices=["dev", "test"], default=None, help="ne garder qu'un split")
    p.add_argument("--cases", type=lambda s: s.split(","), default=None, help="ids à garder")
    p.add_argument("--concurrency", type=int, default=3)
    p.add_argument("--min-confidence", type=float, default=0.6)
    p.add_argument("--levels", type=lambda s: [int(x) for x in s.split(",")], default=[1, 3, 6])
    p.add_argument("--timing-pr", default="https://github.com/dask/dask/pull/12793")
    p.add_argument("--mock-latency", type=float, default=0.5)
    p.add_argument(
        "--real-timing",
        action="store_true",
        help="mesurer les temps avec le vrai LLM (sans cache : coûte des tokens)",
    )
    p.add_argument("--skip-timing", action="store_true")
    p.add_argument("--out", type=Path, default=BENCH / "results")
    args = p.parse_args()

    print("Qualité :", file=sys.stderr)
    q = await quality(args)
    result: dict[str, object] = {
        "date": dt.date.today().isoformat(),
        "provider": args.provider,
        "model": get_llm(args.provider, args.model).model
        if args.provider == "mock"
        else (args.model or "défaut"),
        "judge_model": args.judge_model or "même modèle",
        "judge_context": args.judge_context,
        "judge_mode": args.judge_mode,
        "mcp_tools": args.mcp_tools,
        "prompt_version": PROMPT_VERSION,
        "min_confidence": args.min_confidence,
        "quality": q,
    }
    if not args.skip_timing:
        print("Temps :", file=sys.stderr)
        result["timing"] = await timing(args)
        result["timing_pr"] = args.timing_pr
        result["timing_mode"] = (
            "LLM réel, sans cache"
            if args.real_timing
            else f"latence LLM simulée de {args.mock_latency}s par appel"
        )
    slug = re.sub(r"[^A-Za-z0-9.]+", "-", str(result["model"])).strip("-")
    stem = f"{result['date']}-{args.provider}" + (f"-{slug}" if args.model else "")
    if args.judge_model:
        stem += "-juge-" + re.sub(r"[^A-Za-z0-9.]+", "-", args.judge_model).strip("-")
    if args.judge_context:
        stem += "-ctx"
    if args.mcp_tools:
        stem += "-mcp"
    if args.judge_mode != "filtre":
        stem += f"-{args.judge_mode}"
    dump_json(args.out / f"{stem}.json", result)
    md = markdown(result)
    (args.out / f"{stem}.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
