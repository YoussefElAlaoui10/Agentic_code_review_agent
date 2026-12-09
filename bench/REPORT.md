# Rapport de benchmark

> **État : banc validé, mesure de qualité avec un vrai LLM pas encore faite.** Aucune clé d'API n'était disponible. Le seul run de qualité utilise le fournisseur `mock`, qui applique des règles heuristiques à base de motifs à la place d'un LLM. Ses chiffres valident la mécanique du banc (construction des cas, appariement, métriques) ; ils **ne mesurent pas** la qualité d'une revue par Claude.

## Jeu de données

- 12 cas issus de `targets/` (licence MIT) : 9 bugs injectés et 3 leurres sains.
  - C (cJSON) : comparaison flottante stricte, masque de type retiré, décalage d'un cran dans le parcours d'un tableau.
  - JavaScript (LittleJS) : `mod` faux pour les négatifs, borne `<=` dans `formatTime`, `clamp` retiré de `percent`.
  - Rust (tiny2d) : `key_pressed` qui lit le mauvais ensemble, `released` jamais vidé, unité de temps incohérente.
  - Leurres : un commentaire reformulé (avec un `FIXME`), une variable locale renommée, une ligne de documentation ajoutée.
- Tous les bugs sont **sémantiques** : aucun motif lexical ne les trahit. C'est voulu, pour qu'un outil purement syntaxique ne puisse pas les trouver.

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
