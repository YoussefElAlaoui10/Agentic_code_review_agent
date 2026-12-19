# Résultats du benchmark (2026-12-19, fournisseur `ollama`, modèle `qwen3.5:9b`, juge `même modèle`)

12 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 8 | 1 | 1 | 0.89 | 0.89 | 0.89 |
| Reviewers + juge | 6 | 1 | 3 | 0.86 | 0.67 | 0.75 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 6 | 0 | 3 | 1.00 | 0.67 | 0.80 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| style | 0 | 1 | 0 | 0.00 | 0.00 | 0.00 |
