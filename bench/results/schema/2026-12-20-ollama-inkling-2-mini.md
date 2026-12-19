# Résultats du benchmark (2026-12-20, fournisseur `ollama`, modèle `inkling-2-mini`, juge `même modèle`)

27 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 3 | 0 | 18 | 1.00 | 0.14 | 0.25 |
| Reviewers + juge | 2 | 0 | 19 | 1.00 | 0.10 | 0.17 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 12 | seuls | 2 | 0 | 7 | 1.00 | 0.22 | 0.36 |
| dev | 12 | + juge | 1 | 0 | 8 | 1.00 | 0.11 | 0.20 |
| test | 15 | seuls | 1 | 0 | 11 | 1.00 | 0.08 | 0.15 |
| test | 15 | + juge | 1 | 0 | 11 | 1.00 | 0.08 | 0.15 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 2 | 0 | 18 | 1.00 | 0.10 | 0.18 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
