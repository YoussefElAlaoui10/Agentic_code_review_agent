# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `même modèle`)

25 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 10 | 8 | 2 | 0.56 | 0.83 | 0.67 |
| Reviewers + juge | 9 | 1 | 3 | 0.90 | 0.75 | 0.82 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| test | 25 | seuls | 10 | 8 | 2 | 0.56 | 0.83 | 0.67 |
| test | 25 | + juge | 9 | 1 | 3 | 0.90 | 0.75 | 0.82 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 9 | 1 | 2 | 0.90 | 0.82 | 0.86 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
