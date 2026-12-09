"""Construit le jeu de PR étiquetées du benchmark (`bench/cases/` et `bench/labels/`).

Trois sources, aucune étiquette écrite à la main dans ce dépôt :

1. **Bugs injectés** de l'environnement de test de l'équipe (branche
   `feat/environnement-test`, fichiers `bench/bugs/*.json`) appliqués aux codes
   d'entraînement (branche `feat/cibles-entrainement`, dossier `targets/`).
   Une PR par mutation ; l'étiquette est la ligne réellement modifiée.
   Le titre de la PR est neutre : il ne trahit pas le bug.
2. **PR de démonstration** (`samples/demo_pr.diff` et `bench/demo_pr.labels.json`
   de `feat/environnement-test`), étiquetée par deux relecteurs.
3. **PR dask fusionnées** sans étiquette : pièges à faux positifs. Attention : ces PR
   ont été fusionnées par leur auteur (mainteneur) **sans revue humaine formelle**
   (vérifié avec l'API GitHub) ; « aucun constat attendu » est une hypothèse.

Les fichiers sont lus avec `git show <ref>:<chemin>` (lecture seule, aucune
extraction). Usage : `uv run python bench/build_cases.py`.
"""

from __future__ import annotations

import argparse
import difflib
import json
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "bench" / "cases"
LABELS = ROOT / "bench" / "labels"

ENV_REF = "origin/feat/environnement-test"
TARGETS_REF = "origin/feat/cibles-entrainement"
LANGUAGES = {"cjson": "c", "littlejs": "javascript", "tiny2d": "rust"}

# PR dask fusionnées utilisées comme pièges (hypothèse : aucun constat attendu).
DASK_CLEAN = {
    12797: "lint: Remove SIM102 suppression",
    12800: "Catch narrower exceptions",
    12803: "`has_keyword` to handle unresolved types in keyword detection",
    12804: "Further Python 3.15 support",
    12819: "Fix Bokeh 4 axis access in diagnostics plots",
}


def git_show(ref: str, path: str) -> str:
    out = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    return out.decode("utf-8").replace("\r\n", "\n")


def git_rev(ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", "--short", ref], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def unified(path: str, before: str, after: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=3,
    )
    body = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    return f"diff --git a/{path} b/{path}\n{body}"


def apply_mutation(text: str, mutation: dict[str, str]) -> tuple[str, int, int]:
    """Applique la mutation ; renvoie (texte muté, première ligne, dernière ligne).

    Numéros dans la nouvelle version. Une suppression pure est étiquetée sur la
    ligne qui suit l'endroit supprimé (où un commentaire de revue s'attacherait).
    """
    find, replace = mutation["find"], mutation["replace"]
    if text.count(find) != 1:
        raise ValueError(f"{mutation['id']} : motif présent {text.count(find)} fois")
    start = text.index(find)
    first = text.count("\n", 0, start) + 1
    last = first + max(replace.count("\n") - (1 if replace.endswith("\n") else 0), 0)
    return text.replace(find, replace), first, last


def write_case(case_id: str, diff: str | None, meta: dict[str, Any]) -> None:
    if diff is not None:
        (CASES / f"{case_id}.diff").write_text(diff, encoding="utf-8", newline="\n")
        meta["diff"] = f"cases/{case_id}.diff"
    (LABELS / f"{case_id}.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


def build(env_ref: str, targets_ref: str) -> int:
    CASES.mkdir(parents=True, exist_ok=True)
    LABELS.mkdir(parents=True, exist_ok=True)
    env_sha, targets_sha = git_rev(env_ref), git_rev(targets_ref)
    count = 0

    # 1. Bugs injectés : une PR par mutation.
    for target, language in LANGUAGES.items():
        spec = json.loads(git_show(env_ref, f"bench/bugs/{target}.json"))
        for mutation in spec["mutations"]:
            path = mutation["file"]
            before = git_show(targets_ref, f"targets/{target}/{path}")
            after, first, last = apply_mutation(before, mutation)
            write_case(
                mutation["id"],
                unified(path, before, after),
                {
                    "id": mutation["id"],
                    "kind": "local",
                    "language": language,
                    "title": f"{target} : modification de {path}",
                    "source": (
                        f"mutation {mutation['id']} de bench/bugs/{target}.json "
                        f"({env_ref}@{env_sha}) "
                        f"appliquée à targets/{target}/{path} ({targets_ref}@{targets_sha})"
                    ),
                    "labels": [
                        {
                            "file": path,
                            "line_start": first,
                            "line_end": last,
                            "category": mutation["category"],
                            "note": mutation["note"],
                        }
                    ],
                },
            )
            count += 1

    # 2. PR de démonstration étiquetée par deux relecteurs.
    demo = json.loads(git_show(env_ref, "bench/demo_pr.labels.json"))
    write_case(
        "demo-pr",
        git_show(env_ref, "samples/demo_pr.diff"),
        {
            "id": "demo-pr",
            "kind": "local",
            "language": "python",
            "title": "Ingestion worker: concurrent fetching, cache eviction, CSV export",
            "source": f"samples/demo_pr.diff et bench/demo_pr.labels.json ({env_ref}@{env_sha})",
            "protocol": demo.get("protocol", ""),
            "labels": [
                {
                    "file": lab["path"],
                    "line_start": lab["line"],
                    "line_end": lab["line"],
                    "category": lab["category"],
                    "note": lab["note"],
                }
                for lab in demo["labels"]
            ],
        },
    )
    count += 1

    # 3. PR dask fusionnées : aucun constat attendu.
    for number, title in DASK_CLEAN.items():
        write_case(
            f"dask-{number}",
            None,
            {
                "id": f"dask-{number}",
                "kind": "github",
                "language": "python",
                "pr_url": f"https://github.com/dask/dask/pull/{number}",
                "title": title,
                "source": (
                    "PR de dask/dask fusionnée par son auteur (mainteneur), CI passée, "
                    "sans revue humaine formelle : « aucun constat attendu » est une hypothèse"
                ),
                "labels": [],
            },
        )
        count += 1
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-ref", default=ENV_REF)
    parser.add_argument("--targets-ref", default=TARGETS_REF)
    args = parser.parse_args()
    n = build(args.env_ref, args.targets_ref)
    print(f"{n} cas écrits dans {LABELS.relative_to(ROOT)}/ et {CASES.relative_to(ROOT)}/")


if __name__ == "__main__":
    main()
