# Benchmark de l'assistant de revue de code

Run du 9 décembre 2026, branche `feat/andrew-reviewer`. Les chiffres ci-dessous viennent de `bench/results/2026-12-09*.json`, produits par `bench/run_bench.py`. Aucun ne vient d'une estimation.

> **Pas de LLM dans ce run.** Le projet doit rester gratuit, et aucune clé LLM n'était disponible (GitHub Models a fermé le 30 juillet 2026). Le benchmark compare donc le moteur **`rules`** (relecteur à règles, sans LLM) au moteur **`fake`** (faux LLM qui répond au hasard, servant de plancher). Le même script mesure un vrai LLM dès qu'une clé gratuite est configurée : `uv run python bench/run_bench.py --engine gemini`.

## Protocole

**Jeu de données : 15 PR, 25 étiquettes**, construit par `bench/build_cases.py` à partir de l'environnement de test de l'équipe. Aucune étiquette n'a été écrite ni retouchée dans ce dépôt.

| Groupe | PR | Étiquettes | Langage | Origine |
|---|---|---|---|---|
| Bugs injectés | 9 (une par mutation) | 9 bugs **sémantiques** | C (cJSON), JavaScript (LittleJS), Rust (tiny2d) | `bench/bugs/*.json` de `feat/environnement-test`, appliqués aux codes de `feat/cibles-entrainement`. Le titre de chaque PR est neutre. |
| PR de démonstration | 1 | 16 (motifs et logique) | Python | `samples/demo_pr.diff`, étiquetée indépendamment par deux relecteurs puis réconciliée. Deux défauts sont marqués « SEMANTIC » à dessein. |
| Pièges dask | 5 (#12797, #12800, #12803, #12804, #12819) | 0 | Python | PR réelles fusionnées dans dask/dask. Voir les limites : elles n'ont pas eu de revue humaine. |

**Règle d'appariement** (celle du sujet) : un constat est un vrai positif s'il porte sur **le même fichier**, sur des lignes qui se recouvrent **à ± 3 lignes près**, et dans **la même catégorie**. Chaque étiquette et chaque constat ne comptent qu'une fois, en appariant d'abord les constats les plus confiants. Un constat sans numéro de ligne (portée fichier, comme « test manquant ») correspond à une étiquette du même fichier et de la même catégorie.

**Configuration** : concurrence 3, seuil `--min-confidence 0.6`, juge actif (déterministe avec `rules`). Les PR locales sont relues sur le diff seul ; les PR dask avec le contexte GitHub.

## Résultats

### Moteur `rules` (sans LLM)

| Global | VP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| **tout** | 8 | 5 | 17 | **0,62** | **0,32** | **0,42** |

| Catégorie | VP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| bug | 4 | 0 | 14 | 1,00 | 0,22 | 0,36 |
| test | 2 | 0 | 0 | 1,00 | 1,00 | 1,00 |
| perf | 0 | 0 | 3 | — | 0,00 | 0,00 |
| style | 2 | 5 | 0 | 0,29 | 1,00 | 0,44 |

| Langage | VP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| Python | 8 | 5 | 8 | 0,62 | 0,50 | 0,55 |
| C | 0 | 0 | 3 | — | 0,00 | 0,00 |
| JavaScript | 0 | 0 | 3 | — | 0,00 | 0,00 |
| Rust | 0 | 0 | 3 | — | 0,00 | 0,00 |

### Plancher : moteur `fake` (constats au hasard)

| Global | VP | FP | FN | Précision | Rappel | F1 |
|---|---|---|---|---|---|---|
| tout | 2 | 16 | 23 | 0,11 | 0,08 | 0,09 |

Le faux LLM place ses constats sur des lignes ajoutées au hasard. Il obtient 2 vrais positifs par chance : une ligne tirée tombe à ± 3 lignes d'un bug injecté. Cela donne l'ordre de grandeur du hasard avec cette règle d'appariement. `rules` fait nettement mieux en précision (0,62 contre 0,11) et en rappel (0,32 contre 0,08).

### Séquentiel vs parallèle

Faux LLM avec une latence simulée de 0,4 s par appel, sur les deux plus grosses PR et le vrai contexte GitHub :

| PR | Morceaux | Concurrence | Durée murale | Somme des durées | Accélération |
|---|---|---|---|---|---|
| dask-12797 | 20 | 1 | 8,58 s | 8,58 s | ×1,00 |
| dask-12797 | 20 | 3 | 3,06 s | 8,57 s | ×2,80 |
| dask-12797 | 20 | 6 | 1,63 s | 8,56 s | ×5,25 |
| dask-12800 | 29 | 1 | 10,90 s | 10,89 s | ×1,00 |
| dask-12800 | 29 | 3 | 3,76 s | 10,87 s | ×2,89 |
| dask-12800 | 29 | 6 | 1,85 s | 10,78 s | ×5,82 |

L'accélération est proche de l'idéal (×3 et ×6). L'écart vient des derniers morceaux, quand le nombre de morceaux n'est pas un multiple de la concurrence. Le tri des plus gros morceaux en premier le limite. Avec un vrai LLM, les durées inégales et les quotas (erreurs 429) réduiront ce gain ; ces mesures donnent un plafond, pas une prévision.

## Comparaison avec la revue humaine

**PR de démonstration** (deux relecteurs humains, 16 défauts) : `rules` en retrouve **8**.

- **Ce qu'il retrouve, comme les humains** : l'argument par défaut mutable (`seen=[]`, via ruff B006), l'`except:` nu, `eval` sur une entrée utilisateur, `shell=True`, `== None`, le `print` dans du code de bibliothèque, et les deux fonctions nouvelles sans test.
- **Ce qui lui échappe** : tout ce qui demande de comprendre le code.
  - les appels bloquants dans une coroutine (`time.sleep`, `requests.get`), ce qui fait les 3 défauts `perf` ;
  - un verrou pris sans `try/finally` ;
  - un fichier ouvert sans gestionnaire de contexte ;
  - un `assert` utilisé comme garde d'exécution ;
  - les deux défauts « SEMANTIC » : `payloads[0]` sur une liste vide, et une éviction triée par ordre lexicographique.
- **Ses 2 faux positifs ne sont pas absurdes** : un import inutilisé (`asyncio`, ruff F401) et un `TODO` ajouté sont réels, mais les relecteurs ne les avaient pas jugés dignes d'un commentaire. C'est la différence classique entre un outil, exhaustif sur les motifs, et un humain, qui sélectionne.

**Bugs injectés** (9 bugs sémantiques en C, JS et Rust) : `rules` n'en trouve **aucun**. C'est attendu : une borne `<` devenue `<=`, un masque retiré ou le mauvais ensemble lu ne correspondent à aucun motif. Ce sont précisément les bugs que le reviewer LLM doit trouver, et ce sous-ensemble est le plus instructif pour l'évaluer.

**PR dask** : il n'y a **pas de revue humaine** à laquelle se comparer (voir les limites). `rules` y produit 3 faux positifs, des avertissements ruff B028 (`warnings.warn` sans `stacklevel`) réels mais mineurs, sur des lignes réécrites par une PR de lint.

**En résumé** : sans LLM, l'assistant est **précis sur les motifs connus** (précision 1,00 sur `bug` et `test`) mais **aveugle à la logique** (rappel 0,22 sur `bug`, 0 sur `perf`, 0 hors Python). Un humain fait l'inverse : il trouve la logique mais laisse passer des détails. Le reviewer LLM est conçu pour couvrir ce manque ; le mesurer est la prochaine étape.

## Limites (à lire avant de citer un chiffre)

- **Petit échantillon** : 15 PR et 25 étiquettes. Un seul constat de plus ou de moins déplace la précision d'environ 0,05. Les chiffres par langage reposent sur 3 étiquettes chacun.
- **Pièges dask sans revue humaine** : les 5 PR ont été fusionnées **par leur auteur** (un mainteneur), sans revue formelle ; seul le robot de CI a commenté. C'est vérifié avec l'API GitHub. « Aucun constat attendu » est donc une hypothèse.
- **Biais en faveur de `rules` sur ces pièges** : les règles « tests manquants » et `eval`/`exec` ont été resserrées **après** avoir observé des faux positifs sur #12797, #12800 et #12803, avant la construction du benchmark. Sur ces PR, la précision de `rules` est donc optimiste. Aucune règle n'a été modifiée après ce run.
- **Étiquetage** : les étiquettes de la PR de démonstration viennent de l'équipe, à partir d'un diff écrit pour contenir des défauts typiques. Les bugs injectés sont tous sémantiques et d'une seule ligne. Aucun des deux groupes ne représente une PR réelle moyenne.
- **Diff seul pour les PR locales** : aucun contexte (fichier complet, tests) n'est joint, ce qui désavantagerait un LLM.
- **Pas de mesure LLM** : la qualité du reviewer LLM et l'apport du juge (reviewers seuls contre reviewers + juge) restent à mesurer avec une clé.

## Reproduire

```powershell
$env:GITHUB_TOKEN = gh auth token
uv run python bench/build_cases.py          # régénère bench/cases et bench/labels (lecture seule des branches de l'équipe)
uv run python bench/run_bench.py            # moteurs rules et fake + étude des temps
uv run python bench/run_bench.py --engine gemini --concurrency 1   # avec une clé gratuite
```

Les réponses GitHub sont mises en cache dans `.cache/`, si bien qu'un second run est identique et ne fait aucune requête.
