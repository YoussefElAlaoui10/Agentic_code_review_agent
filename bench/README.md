# Benchmark

Mesure (1) la **qualité** des constats, en précision, rappel et F1, globalement et par catégorie, et (2) le **gain du parallélisme**.

```bash
uv run python bench/run_bench.py                        # fournisseur mock : gratuit, valide le banc
uv run python bench/run_bench.py --provider anthropic   # Claude : coûte des tokens (demander avant)
```

Les résultats sont écrits dans `bench/results/AAAA-MM-JJ-<fournisseur>.{json,md}`. La synthèse commentée est dans [`REPORT.md`](REPORT.md).

## Cas étiquetés (`labels/*.json`)

Chaque fichier décrit une « PR » construite à partir d'un projet de `targets/` :

```json
{
  "id": "cjson-03", "kind": "injected", "target": "cjson",
  "title": "Parcours des éléments d'un tableau",
  "mutations": [{"file": "cJSON.c", "find": "texte exact", "replace": "nouveau texte"}],
  "expected": [{"mutation": 0, "category": "bug", "note": "ce qui est cassé"}]
}
```

- `find` doit apparaître **exactement une fois** dans le fichier, sinon le cas est refusé.
- Les lignes attendues sont calculées à partir de la mutation réellement appliquée. On ne les écrit pas à la main, on ne les ajuste jamais.
- Un cas sans `expected` est un **leurre** : un changement sain d'apparence suspecte, qui mesure les faux positifs.
- Le banc copie la cible dans `bench/.work/` (ignoré par Git). `targets/` n'est jamais modifié.

Jeu actuel : 9 bugs injectés (3 par projet : cJSON en C, LittleJS en JavaScript, tiny2d en Rust) et 3 leurres.

## Règle d'appariement

Un constat est un **vrai positif** s'il porte sur le même fichier, chevauche les lignes de l'étiquette à ±3 lignes près et a la même catégorie. L'appariement est glouton et un-pour-un : les constats de plus forte confiance passent en premier, et chaque étiquette n'est prise qu'une fois.

On compare :
- (a) les **reviewers seuls** : tous les constats bruts ;
- (b) les **reviewers + juge** : la sortie publiée.

## Temps

Une PR réelle à 10 fichiers (dask/dask#12793) est revue avec une concurrence de 1, 3 et 6. Par défaut, la latence LLM est **simulée** (0,5 s par appel) : on mesure l'orchestration sans coût. `--real-timing` mesure avec le vrai LLM, sans cache, ce qui coûte des tokens trois fois.

## PR dask à étiqueter (à valider)

Ces candidats ont une régression documentée. Ils ne sont **pas encore étiquetés** : il faut lire le diff et valider l'emplacement du défaut à la main.

| PR fautive | Corrigée par | Indice |
|---|---|---|
| dask/dask#12373 | dask/dask#12381 | « fixes a regression introduced by #12373 when numpy is not installed » |
| PR ayant corrigé dask/dask#11735 (à retrouver) | dask/dask#11947 | « reverts a performance optimization introduced to address #11735 » (`dask/array/slicing.py`) |

Pour une PR GitHub, le format prévu est `"kind": "github"` avec `"pr_url"` et des étiquettes explicites. Le support dans `run_bench.py` reste à ajouter quand les premières étiquettes seront validées.
