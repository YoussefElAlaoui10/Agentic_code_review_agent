# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `qwen3.5:35b-a3b`)

33 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 19 | 7 | 2 | 0.73 | 0.91 | 0.81 |
| Reviewers + juge | 19 | 7 | 2 | 0.73 | 0.91 | 0.81 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 15 | seuls | 8 | 2 | 1 | 0.80 | 0.89 | 0.84 |
| dev | 15 | + juge | 8 | 2 | 1 | 0.80 | 0.89 | 0.84 |
| test | 18 | seuls | 11 | 5 | 1 | 0.69 | 0.92 | 0.79 |
| test | 18 | + juge | 11 | 5 | 1 | 0.69 | 0.92 | 0.79 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 19 | 6 | 1 | 0.76 | 0.95 | 0.84 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 1 | 0 | 0.00 | 0.00 | 0.00 |
