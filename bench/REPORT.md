# Rapport de benchmark

> **État au 2026-12-19 : premiers runs réels, avec des modèles ouverts exécutés en local** (Ollama, GPU RTX 3080 Ti Laptop 16 Go, 32 Go de RAM). Aucun appel à une API payante. Le run `mock` du 2026-12-09 reste en fin de rapport comme validation du banc.

## Jeu de données

- 12 cas issus de `targets/` (licence MIT) : 9 bugs injectés et 3 leurres sains.
  - C (cJSON) : comparaison flottante stricte, masque de type retiré, décalage d'un cran dans le parcours d'un tableau.
  - JavaScript (LittleJS) : `mod` faux pour les négatifs, borne `<=` dans `formatTime`, `clamp` retiré de `percent`.
  - Rust (tiny2d) : `key_pressed` qui lit le mauvais ensemble, `released` jamais vidé, unité de temps incohérente.
  - Leurres : un commentaire reformulé (avec un `FIXME`), une variable locale renommée, une ligne de documentation ajoutée.
- Tous les bugs sont **sémantiques** : aucun motif lexical ne les trahit. C'est voulu, pour qu'un outil purement syntaxique ne puisse pas les trouver.

## Résultats sur 27 cas, dont 15 mis de côté (2026-12-19)

Après la mise au point des prompts v2 sur les 12 premiers cas (split `dev`), 15 cas nouveaux ont été ajoutés (split `test`) : 11 bugs, 1 problème de performance et 3 leurres, en C, JavaScript et Rust. Ils n'ont servi à ajuster ni les prompts ni les seuils. Prompts v2, reviewers `qwen3.5:9b`.

| Juge | Split | Reviewers seuls (TP/FP/FN) | Avec juge (TP/FP/FN) | Précision | Rappel | F1 (avec juge) |
|---|---|---|---|---|---|---|
| qwen3.5:9b | dev (12) | 8 / 0 / 1 | 8 / 0 / 1 | 1,00 | 0,89 | 0,94 |
| qwen3.5:9b | **test (15)** | 11 / 1 / 1 | 6 / 0 / 6 | 1,00 | 0,50 | 0,67 |
| qwen3.5:35b-a3b | dev (12) | 8 / 0 / 1 | 7 / 0 / 2 | 1,00 | 0,78 | 0,88 |
| qwen3.5:35b-a3b | **test (15)** | 11 / 1 / 1 | 10 / 0 / 2 | 1,00 | 0,83 | 0,91 |

Sources : [`results/27-cas/`](results/27-cas/).

Observations :
- **Sur les cas jamais vus, les reviewers 9B trouvent 11 défauts sur 12** (après le correctif de la boucle de répétition, voir plus bas). C'est proche du score sur `dev` : les prompts v2 ne semblent pas avoir été trop ajustés aux 12 premiers cas.
- **Le juge 9B est trop sévère** : sur `test`, il écarte 4 vrais bugs sur 10. Le **juge MoE 35B-A3B** les garde tous, sans laisser passer de faux positif. C'est le meilleur compromis mesuré.
- **`cjson-04` : boucle de répétition.** Au premier run, le modèle 9B entrait dans une boucle de répétition. Ollama interrompait la génération (« token repeat limit reached ») et, à température 0, les nouveaux essais échouaient à l'identique. Correctif : après une boucle, les nouveaux essais de la même requête passent à une température non nulle avec une pénalité de répétition. Le reviewer signale alors la bonne ligne, mais avec une justification fausse (il affirme que `sizeof("")` vaut 0, alors que cela vaut 1). Les deux juges écartent le constat : le bug reste manqué, cette fois pour une erreur de compréhension du modèle et non plus à cause d'un plantage.
- **`cjson-07` (performance)** : le reviewer voit bien le problème, mais il le classe `bug` au lieu de `perf`. Comme la règle d'appariement exige la même catégorie, cela compte comme un faux positif et un manqué.
- **Échantillon encore petit** : avec 12 défauts, un défaut de différence fait varier le rappel de 8 points.

## Résultats en local (2026-12-19)

Reviewers `qwen3.5:9b` (dense, 6,6 Go, 100 % GPU). Juge : le même modèle, ou `qwen3.5:35b-a3b` (MoE de 35 milliards de paramètres dont environ 3 milliards actifs par token, 22 Go, réparti 64 % GPU / 36 % CPU). Température 0, sortie JSON contrainte.

| Prompts | Juge | Reviewers seuls (TP/FP/FN) | Avec juge (TP/FP/FN) | Précision | Rappel | F1 (avec juge) |
|---|---|---|---|---|---|---|
| v1 (2026-12-09) | qwen3.5:9b | 8 / 1 / 1 | 6 / 1 / 3 | 0,86 | 0,67 | 0,75 |
| v1 (2026-12-09) | qwen3.5:35b-a3b | 8 / 1 / 1 | 8 / 1 / 1 | 0,89 | 0,89 | 0,89 |
| v2 (2026-12-19) | qwen3.5:9b | 8 / 0 / 1 | 8 / 0 / 1 | 1,00 | 0,89 | 0,94 |
| v2 (2026-12-19) | qwen3.5:35b-a3b | 8 / 0 / 1 | 7 / 0 / 2 | 1,00 | 0,78 | 0,88 |

Sources : [`results/2026-12-19-ollama-qwen3.5-9b.md`](results/2026-12-19-ollama-qwen3.5-9b.md), [`results/2026-12-19-ollama-qwen3.5-9b-juge-qwen3.5-35b-a3b.md`](results/2026-12-19-ollama-qwen3.5-9b-juge-qwen3.5-35b-a3b.md) et le dossier [`results/prompts-2026-12-19/`](results/prompts-2026-12-19/).

Observations :
- **Les reviewers 9B trouvent 8 bugs sur 9**, au bon endroit, avec une justification correcte. Le seul manqué est `cjson-02` (masque de type retiré), pour lequel le modèle ne signale rien.
- **Le juge 9B est le maillon faible** : avec les prompts v1, il écarte 2 vrais bugs avec des raisons incohérentes (sa raison confirme le bug, mais il met `keep: false`).
- **Le juge MoE 35B-A3B** garde ces 2 bugs avec les prompts v1. Avec les prompts v2, il commet lui aussi une fois l'incohérence `keep: false` alors que sa raison confirme le bug (`littlejs-02`).
- **Prompts v2** : on a ajouté la règle « un constat décrit toujours un défaut, jamais un compliment ni une simple description ». Le seul faux positif de la v1 disparaît : un constat `style` qui félicitait le commentaire reformulé du leurre cJSON.
- **Temps** : de 1 à 21 s par cas avec le 9B seul. Avec le juge MoE, environ 50 s par cas, car Ollama alterne les deux modèles en mémoire.

**Prudence sur ces chiffres.**
- Les prompts v2 ont été écrits **après** avoir vu les erreurs de la v1 sur ces mêmes 12 cas. Le gain de la v2 est donc probablement surestimé : il faut le confirmer sur des cas nouveaux, jamais vus.
- Avec 9 bugs, un écart d'un seul bug fait varier le rappel de 11 points : les différences entre configurations ne sont pas significatives.

## Résultats (2026-12-09, fournisseur `mock`)

Source : [`results/2026-12-09-mock.md`](results/2026-12-09-mock.md)

| Configuration | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Reviewers seuls | 0 | 1 | 9 | 0,00 | 0,00 | 0,00 |
| Reviewers + juge | 0 | 0 | 9 | 0,00 | 0,00 | 0,00 |

- Comme prévu, les règles heuristiques ne trouvent aucun des 9 bugs sémantiques.
- Le seul constat brut est un **faux positif sur un leurre** : le `FIXME` du commentaire reformulé dans cJSON, avec une confiance de 0,5. Le juge l'écarte, car il est sous le seuil de 0,6. Cela illustre ce que le juge doit apporter : moins de bruit, au prix éventuel de rappel.

## Parallélisme

Revue de dask/dask#12793 (10 fichiers, donc 10 tâches), avec une latence LLM simulée de 0,5 s par appel :

| Concurrence | Revue (s) | Accélération | Théorie ⌈10/c⌉ rondes |
|---|---|---|---|
| 1 | 5,13 | ×1,00 | 10 × 0,5 s = 5,0 s |
| 3 | 2,05 | ×2,50 | 4 × 0,5 s = 2,0 s → ×2,5 |
| 6 | 1,03 | ×5,00 | 2 × 0,5 s = 1,0 s → ×5,0 |

L'accélération colle à la borne théorique : le sémaphore laisse bien passer `c` tâches à la fois et l'orchestration ajoute un coût négligeable. Avec un vrai LLM, les latences sont variables et le gain sera plus faible. La limite de débit (429) de l'API plafonne aussi la concurrence utile ; c'est à mesurer avec `--real-timing`.

## Comparaison avec la revue humaine

Elle n'est **pas encore possible**, pour deux raisons :
- les cas injectés n'ont, par construction, aucune revue humaine d'origine ;
- les PR dask candidates (voir `README.md`) ne sont pas encore étiquetées, et aucune revue par LLM n'a été lancée.

Protocole prévu une fois une clé disponible :
1. lancer `run_bench.py --provider anthropic` ;
2. pour chaque PR dask étiquetée, comparer les constats publiés aux commentaires des relecteurs humains de la PR : défauts trouvés par chacun, faux positifs, temps.

## Limites

- Petit échantillon (12 cas), un seul type de défaut (`bug`) dans les étiquettes actuelles, et aucune étiquette `test`, `perf` ni `style`.
- Les bugs injectés sont des mutations d'une ligne : plus faciles à localiser qu'un défaut réel réparti sur plusieurs fichiers.
- Étiquetage par une seule personne.
- Tolérance de ±3 lignes : un constat proche mais mal ciblé compte comme juste.
