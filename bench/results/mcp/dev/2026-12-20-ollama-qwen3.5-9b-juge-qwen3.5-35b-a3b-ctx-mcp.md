# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `qwen3.5:35b-a3b`)

22 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 8 | 7 | 1 | 0.53 | 0.89 | 0.67 |
| Reviewers + juge | 7 | 2 | 2 | 0.78 | 0.78 | 0.78 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 22 | seuls | 8 | 7 | 1 | 0.53 | 0.89 | 0.67 |
| dev | 22 | + juge | 7 | 2 | 2 | 0.78 | 0.78 | 0.78 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 7 | 2 | 2 | 0.78 | 0.78 | 0.78 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
