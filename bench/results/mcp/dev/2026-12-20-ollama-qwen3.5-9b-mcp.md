# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `même modèle`)

22 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 8 | 7 | 1 | 0.53 | 0.89 | 0.67 |
| Reviewers + juge | 7 | 4 | 2 | 0.64 | 0.78 | 0.70 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 22 | seuls | 8 | 7 | 1 | 0.53 | 0.89 | 0.67 |
| dev | 22 | + juge | 7 | 4 | 2 | 0.64 | 0.78 | 0.70 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 7 | 3 | 2 | 0.70 | 0.78 | 0.74 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| style | 0 | 1 | 0 | 0.00 | 0.00 | 0.00 |
