# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `même modèle`)

27 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 19 | 1 | 2 | 0.95 | 0.91 | 0.93 |
| Reviewers + juge | 8 | 0 | 13 | 1.00 | 0.38 | 0.55 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 12 | seuls | 8 | 0 | 1 | 1.00 | 0.89 | 0.94 |
| dev | 12 | + juge | 5 | 0 | 4 | 1.00 | 0.56 | 0.71 |
| test | 15 | seuls | 11 | 1 | 1 | 0.92 | 0.92 | 0.92 |
| test | 15 | + juge | 3 | 0 | 9 | 1.00 | 0.25 | 0.40 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 8 | 0 | 12 | 1.00 | 0.40 | 0.57 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
