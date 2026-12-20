# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `même modèle`)

18 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 8 | 5 | 1 | 0.61 | 0.89 | 0.73 |
| Reviewers + juge | 8 | 3 | 1 | 0.73 | 0.89 | 0.80 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 18 | seuls | 8 | 5 | 1 | 0.61 | 0.89 | 0.73 |
| dev | 18 | + juge | 8 | 3 | 1 | 0.73 | 0.89 | 0.80 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 8 | 3 | 1 | 0.73 | 0.89 | 0.80 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
