# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `inkling-2-mini`)

27 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 19 | 1 | 2 | 0.95 | 0.91 | 0.93 |
| Reviewers + juge | 19 | 1 | 2 | 0.95 | 0.91 | 0.93 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 12 | seuls | 8 | 0 | 1 | 1.00 | 0.89 | 0.94 |
| dev | 12 | + juge | 8 | 0 | 1 | 1.00 | 0.89 | 0.94 |
| test | 15 | seuls | 11 | 1 | 1 | 0.92 | 0.92 | 0.92 |
| test | 15 | + juge | 11 | 1 | 1 | 0.92 | 0.92 | 0.92 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 19 | 1 | 1 | 0.95 | 0.95 | 0.95 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
