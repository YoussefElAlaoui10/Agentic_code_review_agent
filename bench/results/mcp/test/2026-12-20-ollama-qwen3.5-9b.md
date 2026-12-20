# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `même modèle`)

25 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 11 | 8 | 1 | 0.58 | 0.92 | 0.71 |
| Reviewers + juge | 11 | 2 | 1 | 0.85 | 0.92 | 0.88 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| test | 25 | seuls | 11 | 8 | 1 | 0.58 | 0.92 | 0.71 |
| test | 25 | + juge | 11 | 2 | 1 | 0.85 | 0.92 | 0.88 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 11 | 1 | 0 | 0.92 | 1.00 | 0.96 |
| test | 0 | 1 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
