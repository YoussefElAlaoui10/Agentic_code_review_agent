# Rapport de benchmark

> **État au 2026-12-20 (47 cas, dont 20 leurres difficiles ; juge v4 ; outils MCP testés) : runs réels avec des modèles ouverts exécutés en local** (Ollama, GPU RTX 3080 Ti Laptop 16 Go, 32 Go de RAM). Aucun appel à une API payante. Le run `mock` du 2026-12-09 reste en fin de rapport comme validation du banc.

## Jeu de données

- 47 cas issus de `targets/` (licence MIT), répartis en deux splits :
  - `dev` (22 cas : 9 bugs, 3 leurres simples, 10 leurres difficiles), utilisés pendant la mise au point des prompts ;
  - `test` (25 cas : 11 bugs, 1 problème de performance, 3 leurres simples, 10 leurres difficiles), mis de côté et jamais utilisés pour ajuster quoi que ce soit.
- Les **leurres difficiles** (20, ajoutés le 2026-12-20 ; les 8 derniers : chiffres hexadécimaux réordonnés ou décalés avant l'ajout, `for` au lieu de `while`, écart de `rand` écrit dans l'autre sens, `Number.isInteger`, `Number.isNaN`, `retain` au lieu de `remove`, `f32::from`) sont des changements sains qui ressemblent à des bugs : terminateur écrit `+ 1` au lieu de `+ sizeof("")`, boucles réécrites (autre sens, `for` au lieu de `while`) avec le même parcours, triangles d'un quad réordonnés, bornes de caméra dérivées (`l = -r`), raccourci « même pointeur » retiré de `case_insensitive_strcmp`, valeur de retour de `HashSet::insert` utilisée, couleur déstructurée, `d + d` au lieu de `d*2`. Ils servent à mesurer si le juge filtre les faux positifs.
- Cas `dev` :
  - C (cJSON) : comparaison flottante stricte, masque de type retiré, décalage d'un cran dans le parcours d'un tableau.
  - JavaScript (LittleJS) : `mod` faux pour les négatifs, borne `<=` dans `formatTime`, `clamp` retiré de `percent`.
  - Rust (tiny2d) : `key_pressed` qui lit le mauvais ensemble, `released` jamais vidé, unité de temps incohérente.
  - Leurres : un commentaire reformulé (avec un `FIXME`), une variable locale renommée, une ligne de documentation ajoutée.
- Tous les bugs sont **sémantiques** : aucun motif lexical ne les trahit. C'est voulu, pour qu'un outil purement syntaxique ne puisse pas les trouver.

## Modèles et harness essayés

| Modèle / outil | Type | Rôle testé | Statut |
|---|---|---|---|
| `mock` (règles heuristiques) | aucun LLM | validation du banc | 0 bug trouvé, comme attendu |
| `qwen3.5:9b` (Q4_K_M, 6,6 Go) | dense, 100 % GPU | reviewer et juge | **reviewer retenu** |
| `qwen3.5:35b-a3b` (22 Go) | MoE, ~3B actifs, 64 % GPU | juge | **juge retenu** (avec contexte) |
| `inkling-2-mini` (19 Go) | MoE, ~3,4B actifs | reviewer et juge | écarté : 3 défauts sur 21 en reviewer, garde presque tout en juge |
| `qwen4:35b-a3b` | MoE, 36 Go même en q4 | — | écarté : ne tient pas en 16 Go de VRAM + 32 Go de RAM |
| Pi (`@earendil-works/pi-coding-agent`) + `qwen3.5:9b` | harness | reviewer | F1 0,79 contre 0,93 pour notre pipeline à modèle égal (27 cas) |
| Claude / OpenAI | API payantes | — | clients implémentés, non utilisés (choix du local, sans coût) |

Optimisations successives (détails dans les sections ci-dessous et dans `docs/rapport/sections/journal.tex`) : prompts v2 (pas de constat sans défaut), nouvel essai moins déterministe après une boucle de répétition, repli sur le diff seul si le prompt dépasse la fenêtre, sortie contrainte par schéma JSON, juge v3 (sens du diff, raison avant décision), juge plus grand, contexte du fichier pour le juge, juge v4 (définition de `confidence`), mode moyenne, outils MCP pour les reviewers.

## Outils MCP pour les reviewers, 20 leurres difficiles (2026-12-20)

Deux changements :
- **8 leurres difficiles de plus** (4 `dev`, 4 `test`), soit 20 au total et 47 cas ;
- **outils des reviewers via MCP** (`--mcp-tools`) : un serveur MCP `outils-de-code` (`review-tools-mcp`) expose `read_file`, `search_repo`, `find_definition`, `find_references` et `list_dir` ; les reviewers deviennent des clients MCP (découverte par `list_tools`, appels par `call_tool`, noms d'outils contraints par le schéma). Le message du reviewer décrit ces outils et demande de vérifier le code autour avant de signaler une vérification retirée.

Protocole : `dev` d'abord, puis `test` une seule fois, sans réglage entre les deux. 47 cas, 21 défauts (9 `dev`, 12 `test`), reviewers `qwen3.5:9b`, juge v4 :

| Outils des reviewers | Juge | dev (TP/FP/FN) | test (TP/FP/FN) | F1 total |
|---|---|---|---|---|
| intégrés | aucun | 8 / 8 / 1 | 11 / 8 / 1 | 0,68 |
| intégrés | qwen3.5:9b | 8 / 4 / 1 | 11 / 2 / 1 | 0,83 |
| **intégrés** | **qwen3.5:35b-a3b + contexte** | 8 / 2 / 1 | 10 / 0 / 2 | **0,88** |
| MCP | aucun | 8 / 7 / 1 | 10 / 8 / 2 | 0,67 |
| MCP | qwen3.5:9b | 7 / 4 / 2 | 9 / 1 / 3 | 0,76 |
| MCP | qwen3.5:35b-a3b + contexte | 7 / 2 / 2 | 8 / 0 / 4 | 0,79 |

Source : [`results/mcp/`](results/mcp/) (`dev/` et `test/`).

Ce qu'on en retient :
1. **Les outils MCP n'améliorent pas les résultats, parce que le modèle 9B ne s'en sert presque pas.** Sur les 67 réponses de reviewers des runs MCP, 6 contiennent des appels d'outils, et `find_definition`/`find_references` n'ont été appelés que deux fois. Les écarts observés viennent surtout du message modifié (qui change les sorties d'un modèle déterministe), pas des outils.
2. **Les 20 leurres difficiles piègent souvent les reviewers** (16 faux positifs sur 47 cas sans juge) : le juge est indispensable. Le juge MoE 35B-A3B avec contexte garde la meilleure configuration (F1 0,88 ; aucun faux positif sur `test`).
3. **L'infrastructure est prête pour un modèle plus agentique** : le même serveur MCP peut servir à un modèle qui appelle vraiment ses outils (modèle plus grand, ou harness comme Pi), ce que le 9B ne fait pas.

## Juge v4 et 12 leurres difficiles (2026-12-20)

Deux changements par rapport à la section suivante :
- **6 leurres difficiles de plus** (3 `dev`, 3 `test`), soit 12 au total ;
- **juge v4** : le prompt définit `confidence` comme la probabilité que le constat soit un vrai défaut (un rejet a une confiance inférieure à 0,5), et le code convertit un rejet noté 0,5 ou plus en `1 − c`. C'était la cause de l'échec du mode moyenne.

Protocole : les six configurations ont d'abord été lancées sur `dev` seul ; la configuration retenue a été choisie sur `dev` ; `test` a ensuite été mesuré une seule fois pour toutes. 39 cas, 21 défauts (9 `dev`, 12 `test`), reviewers `qwen3.5:9b` :

| Juge | Options | dev (TP/FP/FN) | F1 dev | test (TP/FP/FN) | F1 test | F1 total |
|---|---|---|---|---|---|---|
| aucun (reviewers seuls) | — | 8 / 5 / 1 | 0,73 | 11 / 5 / 1 | 0,79 | 0,76 |
| qwen3.5:9b | — | 8 / 3 / 1 | 0,80 | 11 / 1 / 1 | 0,92 | 0,86 |
| qwen3.5:9b | moyenne | 8 / 3 / 1 | 0,80 | 11 / 1 / 1 | 0,92 | 0,86 |
| qwen3.5:9b | contexte | 8 / 3 / 1 | 0,80 | 10 / 1 / 2 | 0,87 | 0,84 |
| qwen3.5:9b | contexte + moyenne | 8 / 3 / 1 | 0,80 | 10 / 1 / 2 | 0,87 | 0,84 |
| **qwen3.5:35b-a3b (MoE)** | **contexte** | 8 / 2 / 1 | **0,84** | 10 / 0 / 2 | 0,91 | **0,88** |
| qwen3.5:35b-a3b (MoE) | contexte + moyenne | 8 / 2 / 1 | 0,84 | 10 / 0 / 2 | 0,91 | 0,88 |

Source : [`results/juge-v4/`](results/juge-v4/) (`dev/` et `test/`).

Ce qu'on en retient :
1. **Le juge est maintenant clairement utile** : sans juge, F1 0,76 (10 faux positifs sur 39 cas) ; avec juge, 0,86 à 0,88 (2 à 4 faux positifs), pour au plus un vrai bug perdu.
2. **Le mode moyenne fonctionne une fois `confidence` bien définie**, mais il donne exactement les mêmes résultats que le mode filtre : sur ce jeu, quand le juge rejette, il est assez sûr pour faire passer la moyenne sous le seuil.
3. **Configuration retenue (choisie sur `dev`) : juge MoE `qwen3.5:35b-a3b` avec contexte.** Sur `test`, elle n'a aucun faux positif (précision 1,00) ; le juge 9B sans contexte fait à peine mieux en F1 (0,92 contre 0,91) en gardant un bug de plus. Les écarts tiennent à un ou deux cas : les deux juges sont à égalité au vu de la taille du jeu.
4. **Le contexte du fichier n'aide pas le juge 9B** (il lui fait perdre un vrai bug sur `test`) et sert au juge MoE.
5. **Les leurres qui résistent à tous les juges** : `cjson-leurre5` (raccourci « même pointeur » retiré) et `tiny2d-leurre5` (valeur de retour de `HashSet::insert`). Le juge croit qu'on a supprimé une vérification utile ; il faudrait qu'il raisonne sur la boucle qui suit.
6. **Les 3 nouveaux leurres `test` n'ont piégé aucun reviewer** : la difficulté d'un leurre dépend du modèle, il faut en écrire plus pour mesurer finement.

## Leurres difficiles : le juge devient utile (2026-12-20, 6 leurres, juge v3)

Les 27 premiers cas ne permettaient pas de juger le juge : les reviewers ne produisaient presque aucun faux positif. On a donc ajouté 6 leurres difficiles (3 `dev`, 3 `test`) et deux options au juge :
- `--judge-context` : le juge reçoit un extrait numéroté de la nouvelle version du fichier (±40 lignes autour de chaque constat). Avant, il n'avait que le diff, alors que le relecteur avait le fichier ;
- `--judge-mode moyenne` : le juge ne supprime plus directement ; la confiance finale est la moyenne relecteur/juge, puis le seuil 0,6 s'applique.

Rien d'autre n'a changé (mêmes prompts, mêmes réponses des reviewers grâce au cache). 33 cas, 21 défauts (9 `dev`, 12 `test`), reviewers `qwen3.5:9b` :

| Juge | Options | dev (TP/FP/FN) | test (TP/FP/FN) | F1 total |
|---|---|---|---|---|
| aucun (reviewers seuls) | — | 8 / 2 / 1 | 11 / 5 / 1 | 0,81 |
| qwen3.5:9b | — | 8 / 1 / 1 | 10 / 1 / 2 | **0,88** |
| qwen3.5:9b | contexte | 8 / 1 / 1 | 10 / 1 / 2 | **0,88** |
| qwen3.5:9b | moyenne | 8 / 2 / 1 | 11 / 5 / 1 | 0,81 |
| qwen3.5:9b | contexte + moyenne | 8 / 2 / 1 | 11 / 5 / 1 | 0,81 |
| qwen3.5:35b-a3b (MoE) | — | 7 / 1 / 2 | 10 / 2 / 2 | 0,83 |
| qwen3.5:35b-a3b (MoE) | contexte | 8 / 1 / 1 | 10 / 2 / 2 | 0,86 |
| qwen3.5:35b-a3b (MoE) | contexte + moyenne | 8 / 2 / 1 | 11 / 5 / 1 | 0,81 |

Source : [`results/juge-ctx/`](results/juge-ctx/). Un des FP de chaque ligne est `cjson-07` (problème de performance trouvé mais classé `bug`).

Ce qu'on en retient :
1. **Avec des leurres difficiles, le juge sert.** Les reviewers tombent dans 5 des 6 leurres (6 faux positifs). Le juge 9B en écarte 5 et ne laisse passer que `littlejs-leurre3`, au prix d'un vrai bug perdu (`cjson-04` ou `cjson-05` selon l'option). Le F1 passe de 0,81 à 0,88. Le résultat de la synthèse précédente (« le juge n'aide pas ») venait donc du jeu de données, pas du juge.
2. **Le juge MoE 35B-A3B ne fait pas mieux que le 9B.** Avec ~3B paramètres actifs, il n'est pas plus « fort » en raisonnement ; il laisse passer un leurre de plus sur `test`.
3. **Le contexte du fichier aide un peu le juge 35B** (il ne rejette plus `littlejs-03` : F1 0,83 → 0,86), et ne change pas le total du 9B (il garde `cjson-04` mais rejette `cjson-05`). Effet faible, à confirmer sur plus de cas.
4. **Le mode moyenne ne filtre rien, et la cause est un défaut de conception.** Quand le juge rejette un constat, il met souvent une `confidence` élevée (0,9 à 1,0) : il l'interprète comme sa certitude sur son verdict, pas comme la probabilité que le constat soit réel. La moyenne reste alors au-dessus du seuil. Pour que ce mode fonctionne, il faudrait définir `confidence` sans ambiguïté dans le prompt du juge (à valider sur `dev` d'abord).
5. Configuration recommandée à ce stade (remplacée par la section juge v4 ci-dessus) : reviewers `qwen3.5:9b` + juge `qwen3.5:9b` en mode filtre (F1 0,88 sur 33 cas ; précision 0,90).

## Synthèse (2026-12-20) : sortie contrainte par schéma, juge v3

Configuration actuelle du pipeline :
- les réponses des modèles locaux sont **contraintes par le schéma JSON exact** attendu (reviewer et juge) ;
- **prompts du juge v3** : explication du sens du diff (`-` ancien, `+` nouveau) et raison écrite **avant** la décision. Ce changement a été validé sur `dev` seulement, puis mesuré une seule fois sur `test`.

27 cas ; les 21 défauts se répartissent en 9 `dev` et 12 `test`.

| Reviewers | Juge | Reviewers seuls, test (TP/FP/FN) | Avec juge, test (TP/FP/FN) | F1 test (juge) | F1 total (juge) |
|---|---|---|---|---|---|
| qwen3.5:9b | qwen3.5:9b | 11 / 1 / 1 | 10 / 1 / 2 | 0,87 | 0,90 |
| qwen3.5:9b | qwen3.5:35b-a3b (MoE) | 11 / 1 / 1 | 10 / 1 / 2 | 0,87 | 0,87 |
| qwen3.5:9b | inkling-2-mini (MoE) | 11 / 1 / 1 | 9 / 1 / 3 | 0,82 | 0,84 |
| inkling-2-mini | inkling-2-mini | 1 / 0 / 11 | 1 / 0 / 11 | 0,15 | 0,25 |
| *Pi + qwen3.5:9b (sans juge)* | — | 9 / 2 / 3 | — | 0,78 (sans juge) | 0,79 |

Sources : [`results/juge-v3/`](results/juge-v3/), [`results/schema/`](results/schema/) (juge v2 avec schéma) et [`results/pi/`](results/pi/).

Ce qu'on en retient :
1. **Les reviewers `qwen3.5:9b` sont solides** : 19 défauts sur 21 au total, et 11 sur 12 sur les cas jamais vus, avec un seul faux positif. Ce faux positif est le problème de performance `cjson-07`, bien trouvé mais classé `bug`.
2. **Le juge n'apporte rien sur ce jeu de données ; il coûte même du rappel.** Les reviewers ne produisent presque aucun faux positif, donc le juge n'a rien à filtrer : il ne peut qu'écarter de vrais bugs. Pour évaluer son utilité, il faut des cas qui piègent les reviewers (des leurres plus difficiles). Avec ce jeu, la meilleure configuration est **reviewers seuls** (F1 0,93).
3. **La forme de la sortie compte autant que le modèle.** Avec la seule contrainte `format=json`, Inkling ne suivait pas l'enveloppe attendue et ne trouvait rien. Avec le schéma, il répond correctement. Pour le juge 9B, le schéma l'obligeait d'abord à décider `keep` avant d'argumenter : son rappel sur `test` tombait à 0,25. Mettre la raison en premier et expliquer le sens du diff le remonte à 0,83.
4. **Inkling 2 Mini, en reviewer, ne trouve que 3 défauts sur 21** : il renvoie presque toujours une liste vide. En juge, il garde presque tout. Il est nettement en dessous de Qwen3.5-9B pour cette tâche, du moins via Ollama 0.40 et avec nos prompts en français.
5. **À même modèle, notre pipeline bat Pi** (F1 0,93 contre 0,79), surtout grâce à la sortie contrainte et au diff annoté.

## Résultats sur 27 cas, dont 15 mis de côté (2026-12-19)

*Runs antérieurs au schéma JSON et au juge v3, conservés pour l'historique.*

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

## Comparaison de harness : notre pipeline contre Pi

[Pi](https://github.com/earendil-works/pi) (MIT) est un agent de code minimaliste : une seule boucle, ses outils propres et un prompt système court. On le lance sur les 27 cas avec le **même modèle** (`qwen3.5:9b`), les **mêmes règles de revue** (section copiée de `prompts/reviewer.md`) et des outils en lecture seule (`read`, `grep`, `find`, `ls`). Il reçoit le diff sur l'entrée standard et travaille dans la copie du dépôt après changement. Script : [`run_pi.py`](run_pi.py). Les deux tournent avec une fenêtre de contexte de 16K tokens.

| Harness | TP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Notre pipeline (reviewers seuls, sans juge) | 19 | 1 | 2 | 0,95 | 0,90 | 0,93 |
| Pi (un seul agent) | 15 | 2 | 6 | 0,88 | 0,71 | 0,79 |

Source : [`results/pi/`](results/pi/).

Ce qui explique l'écart :
- **4 des 6 défauts manqués par Pi sont des erreurs de format.** Sa réponse finale ne contient pas de JSON exploitable. Notre pipeline contraint la sortie en JSON et demande une réparation en cas d'échec.
- **Ses 2 faux positifs tombent sur la bonne ligne, mais en catégorie `test`** (« pas de test pour ce changement ») au lieu du bug.
- **Notre pipeline donne au modèle le diff annoté de numéros de ligne**, plus le fichier complet et le test lié. Pi doit retrouver lui-même les lignes et le contexte.

## Parallélisme

### Avec un vrai modèle local

Revue de dask/dask#12793 (10 tâches) par `qwen3.5:9b` sur une seule GPU, sans cache. Ollama dispose de 4 emplacements parallèles. Avant chaque niveau, le modèle est déjà chargé, et un préfixe unique empêche de réutiliser le cache de prompts du niveau précédent.

| Concurrence | Revue (s) | Somme des tâches (s) | Accélération |
|---|---|---|---|
| 1 | 57,5 | 57,5 | ×1,00 |
| 2 | 50,5 | 97,3 | ×1,14 |
| 4 | 39,8 | 145,3 | ×1,45 |

Source : [`results/temps-reel/`](results/temps-reel/). Le gain est modeste parce que les reviewers partagent **la même GPU** : chaque requête ralentit quand plusieurs tournent en même temps (la somme des durées des tâches augmente). Le parallélisme rapporte beaucoup plus avec une API distante, où chaque requête est servie par du matériel séparé. Une première mesure, sans préchargement ni préfixe unique, donnait un ×2,59 impossible avec 2 reviewers : la mesure du niveau 1 comprenait le chargement du modèle. Elle a été écartée.

Cette PR a aussi révélé un défaut : sur deux fichiers, le fichier complet plus le test dépassaient les 16K tokens du modèle, et ces tâches échouaient. Le reviewer relance désormais une fois avec le diff seul et laisse un avertissement.

### Avec une latence simulée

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
