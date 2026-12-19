# Résultats du benchmark (2026-12-19, fournisseur `ollama`, modèle `inkling-2-mini`, juge `même modèle`)

27 cas, seuil de confiance 0.6.

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 0 | 0 | 21 | 0.00 | 0.00 | 0.00 |
| Reviewers + juge | 0 | 0 | 21 | 0.00 | 0.00 | 0.00 |

Par split (`dev` : cas vus pendant la mise au point ; `test` : cas mis de côté) :

| Split | Cas | Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|---|---|
| dev | 12 | seuls | 0 | 0 | 9 | 0.00 | 0.00 | 0.00 |
| dev | 12 | + juge | 0 | 0 | 9 | 0.00 | 0.00 | 0.00 |
| test | 15 | seuls | 0 | 0 | 12 | 0.00 | 0.00 | 0.00 |
| test | 15 | + juge | 0 | 0 | 12 | 0.00 | 0.00 | 0.00 |

Par catégorie (reviewers + juge) :

| Catégorie | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 0 | 0 | 20 | 0.00 | 0.00 | 0.00 |
| test | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
| perf | 0 | 0 | 1 | 0.00 | 0.00 | 0.00 |
| style | 0 | 0 | 0 | 0.00 | 0.00 | 0.00 |
