# Résultats du benchmark (2026-12-19, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `qwen3.5:35b-a3b`)

27 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 19 | 1 | 2 | 0.95 | 0.91 | 0.93 |
| Reviewers + juge | 17 | 0 | 4 | 1.00 | 0.81 | 0.90 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 12 | seuls | 8 | 0 | 1 | 1.00 | 0.89 | 0.94 |
| dev | 12 | + juge | 7 | 0 | 2 | 1.00 | 0.78 | 0.88 |
| test | 15 | seuls | 11 | 1 | 1 | 0.92 | 0.92 | 0.92 |
| test | 15 | + juge | 10 | 0 | 2 | 1.00 | 0.83 | 0.91 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 17 | 0 | 3 | 1.00 | 0.85 | 0.92 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
