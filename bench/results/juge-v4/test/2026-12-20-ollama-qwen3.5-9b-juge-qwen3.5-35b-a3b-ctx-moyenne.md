# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `qwen3.5:35b-a3b`)

21 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 11 | 5 | 1 | 0.69 | 0.92 | 0.79 |
| Reviewers + juge | 10 | 0 | 2 | 1.00 | 0.83 | 0.91 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| test | 21 | seuls | 11 | 5 | 1 | 0.69 | 0.92 | 0.79 |
| test | 21 | + juge | 10 | 0 | 2 | 1.00 | 0.83 | 0.91 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 10 | 0 | 1 | 1.00 | 0.91 | 0.95 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
