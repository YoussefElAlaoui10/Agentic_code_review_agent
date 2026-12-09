# Assistant agentique de revue de code

Relit une pull request GitHub et produit des **constats structurés** (bug, style, tests manquants, performance) avec sévérité, confiance et justification, regroupés dans une **Review Card**.

```
Fichiers modifiés ──► Orchestrateur ──► Reviewer 1..N (en parallèle) ──► Juge ──► Review Card
```

| Étape | Module | Rôle |
|---|---|---|
| Récupération | `fetch.py` | `GET /pulls/{n}` et `/pulls/{n}/files` (paginé), filtrage des lockfiles / fichiers générés / binaires, découpage des gros patchs par hunk sous un budget de tokens. |
| Orchestrateur | `orchestrator.py` | Décide quoi relire et quel contexte joindre à chaque morceau : fichier à la tête de la PR (entier, ou extrait centré sur les lignes modifiées), test associé, tests modifiés par la PR. Plus gros morceaux en premier. |
| Reviewers | `reviewer.py`, `rules.py` | Un relecteur par morceau : LLM (`reviewer.py`) ou **règles sans LLM** (`rules.py`, défaut). Un appel LLM par morceau, en parallèle (`asyncio.gather` + `Semaphore(N)`). Sortie JSON validée par Pydantic, une tentative de réparation, timeouts, retries avec backoff, gestion du 429. Un échec n'arrête jamais la revue. |
| Juge | `judge.py` | Fusionne les doublons, recalibre confiance et sévérité avec le diff sous les yeux, écarte ce qui est sous `--min-confidence`, trie par sévérité puis confiance. Chaque rejet est tracé avec son motif. |
| Review Card | `report.py` | Carte terminal (`rich`), `review.json`, `review.md`, groupés par catégorie ; option `--post` pour publier en commentaires sur la PR. |
| Moteurs | `rules.py`, `simulated.py`, `llm.py` | `rules` (défaut, sans LLM), `fake` (LLM simulé), ou un vrai LLM derrière l'interface `LLMClient` (gratuits avec clé : Gemini, Groq, OpenRouter, Hetzner ; local : Ollama ; payants : Anthropic, OpenAI) ; cache disque des réponses. |

Les prompts système sont dans [`prompts/reviewer.md`](prompts/reviewer.md) et [`prompts/judge.md`](prompts/judge.md) ; leur hash est consigné dans chaque rapport.

## Installation

Python 3.11+ et [uv](https://docs.astral.sh/uv/) :

```bash
uv sync                       # dépendances + outils de dev
uv sync --extra anthropic     # seulement pour le fournisseur payant Anthropic
```

## Moteurs de revue : aucun coût par défaut

Le prototype tourne **sans LLM, sans clé et sans compte**. Le moteur se choisit avec `--provider` (ou `LLM_PROVIDER`) :

| Moteur | Coût | Ce qu'il fait | À utiliser pour |
|---|---|---|---|
| **`rules`** (défaut) | gratuit, hors ligne | Relecteur à règles : **ruff** sur les lignes ajoutées (analyse statique, le code n'est jamais exécuté), débogage oublié (`breakpoint`, `debugger`, `print`), `except` trop large ou exception avalée, `eval`/`exec`, `shell=True`, TLS désactivé, secret en clair, fonctions C dangereuses, nouvelle logique sans test. Constats **réels** et déterministes ; les erreurs de logique lui échappent. | Revues réelles sans LLM, **référence de base** du benchmark |
| **`fake`** | gratuit, hors ligne | Faux LLM : passe par toute la chaîne LLM (reviewer, réparation JSON, juge) avec une latence simulée (`--fake-latency`), et renvoie des constats **marqués `[SIMULÉ]`**, sans aucune analyse. La carte affiche un avertissement. | Démonstrations, tests de bout en bout, **mesures de parallélisme** |
| un LLM (ci-dessous) | gratuit avec une clé, ou payant | Vraie relecture par un modèle de langage. | Mesurer la **qualité** d'une revue LLM |

Avec `rules`, le juge reste déterministe (fusion des doublons, seuil, tri) : aucun appel réseau autre que GitHub.

### Vrais LLM (optionnels)

Ces services ont une offre gratuite **sans carte bancaire** (compte gratuit + clé), tous via l'API compatible OpenAI :

| `--provider` | Inscription (gratuite) | Variable | Modèle par défaut | Quotas gratuits (indicatifs, fin 2026) |
|---|---|---|---|---|
| `gemini` (défaut) | [aistudio.google.com/apikey](https://aistudio.google.com/apikey), compte Google | `GEMINI_API_KEY` | `gemini-2.5-flash` (`GEMINI_MODEL`) | non publiés, visibles dans AI Studio |
| `groq` | [console.groq.com/keys](https://console.groq.com/keys) | `GROQ_API_KEY` | `openai/gpt-oss-120b` (`GROQ_MODEL`) | ≈ 30 req/min, 1 000 req/jour, 200 000 tokens/jour |
| `openrouter` | [openrouter.ai/keys](https://openrouter.ai/keys) | `OPENROUTER_API_KEY` | à choisir, suffixe `:free` (`OPENROUTER_MODEL`) | ≈ 20 req/min, 50 req/jour |
| `hetzner` | compte Hetzner, service expérimental | `HETZNER_API_KEY` | `Qwen/Qwen3.6-35B-A3B-FP8` (`HETZNER_MODEL`) | élevés, sans garantie de service |
| `ollama` | [ollama.com](https://ollama.com), en local | — (`OLLAMA_BASE_URL`, `OLLAMA_MODEL`) | `qwen2.5-coder:7b` | aucun, mais ≈ 8 Go de RAM libres |
| `anthropic`, `openai` | payants | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | `claude-opus-5-5` / à choisir | — |

Ces offres changent souvent (GitHub Models, par exemple, a fermé le 30 juillet 2026) : vérifier les quotas sur la page de chaque service. Sur l'offre gratuite de Gemini, Google peut utiliser les requêtes pour améliorer ses produits ; ce n'est pas un problème pour du code public comme dask, mais ne pas y envoyer de code confidentiel.

PowerShell :

```powershell
$env:GITHUB_TOKEN = gh auth token          # lecture des PR
uv run review https://github.com/dask/dask/pull/12797                     # sans LLM (rules)
$env:GEMINI_API_KEY = "…"                  # optionnel : clé gratuite Google AI Studio
uv run review https://github.com/dask/dask/pull/12797 --provider gemini --concurrency 1
```

**Rester dans les quotas gratuits d'un LLM :**
- le cache disque (`.cache/`) rend chaque revue déjà faite gratuite et instantanée à rejouer ;
- les erreurs 429 sont gérées (attente du délai indiqué, puis nouvelle tentative) ;
- `--context-chars` limite le contexte joint à chaque morceau (12 000 caractères ≈ 3 000 tokens par défaut, `0` = diff seul) ;
- `--no-judge` économise les appels du juge, `--concurrency 1` lisse le débit.

Si un service refuse la sortie JSON contrainte par schéma, le client bascule automatiquement sur du JSON libre, toujours validé par Pydantic.

## Utilisation

```bash
uv run review https://github.com/dask/dask/pull/12803 --concurrency 3 --min-confidence 0.6 --provider rules
```

| Option | Défaut | Effet |
|---|---|---|
| `--concurrency`, `-c` | 3 | Nombre de reviewers (et d'appels du juge) en parallèle. |
| `--min-confidence` | 0.6 | Seuil sous lequel le juge écarte un constat. |
| `--model`, `-m` | selon le fournisseur | Modèle (voir le tableau des fournisseurs). |
| `--provider` | `$LLM_PROVIDER` ou `rules` | `rules` (sans LLM), `fake` (simulé), `gemini`, `groq`, `openrouter`, `hetzner`, `ollama`, `anthropic`, `openai`. |
| `--fake-latency` | 0.5 | Latence simulée par appel avec `--provider fake`. |
| `--effort` | `medium` | Niveau d'effort (Anthropic uniquement). |
| `--judge / --no-judge` | juge actif | `--no-judge` : reviewers seuls (doublons fusionnés et seuil appliqués quand même). |
| `--out`, `-o` | `.` | Dossier de `review.json` et `review.md`. |
| `--cache / --no-cache`, `--cache-dir` | `.cache` | Cache disque des réponses GitHub et LLM (revues rejouables gratuitement). |
| `--ignore` | — | Motif glob supplémentaire à ignorer (répétable). |
| `--max-chunk-tokens` | 3000 | Budget par morceau de diff. |
| `--context-chars` | 12000 | Contexte joint par morceau (fichier, test) ; `0` = diff seul. |
| `--post` | désactivé | Publie la review en commentaires sur la PR, **après confirmation** (`--yes` pour l'automatiser). |
| `--fail-on` | `none` | Code de sortie 3 si un constat atteint cette sévérité (utile en CI). |
| `--quiet`, `--verbose` | — | Sans carte terminal / journal détaillé (début et fin de chaque reviewer). |

Codes de sortie : `0` succès, `1` erreur GitHub ou tous les reviewers en échec, `2` mauvaise utilisation, `3` seuil `--fail-on` atteint.

## Exemple d'exécution

Vraie revue de [dask/dask#12797](https://github.com/dask/dask/pull/12797) (« lint: Remove SIM102 suppression », 20 fichiers) avec le moteur par défaut, sans LLM :

```text
$ uv run review https://github.com/dask/dask/pull/12797
┌──────────────────────────────────── Review Card ────────────────────────────────────┐
│ https://github.com/dask/dask/pull/12797                                             │
│ 3 constat(s) retenu(s) sur 3 · 0 écarté(s) · 20 morceau(x), 0 en échec              │
│ Relecteur à règles, sans LLM : seuls des motifs connus sont détectés (ruff, débogage│
│ oublié, exceptions, secrets, tests manquants…) ; les erreurs de logique lui         │
│ échappent.                                                                          │
└─────────────────────────────────────────────────────────────────────────────────────┘

Style (3)
│ faible │ dask/array/fft.py:153                        │ ruff B028 : No explicit `stacklevel` … │ 0.65 │
│ faible │ dask/dataframe/dask_expr/_collection.py:4250 │ ruff B028 : No explicit `stacklevel` … │ 0.65 │
│ faible │ dask/dataframe/dask_expr/_collection.py:4809 │ ruff B028 : No explicit `stacklevel` … │ 0.65 │

Rapport écrit dans review.json et review.md
```

Les trois constats sont réels : la PR réécrit des blocs contenant `warnings.warn(...)` sans `stacklevel`. Sur des PR dask déjà relues et fusionnées (#12800, #12803, #12804, #12819), le moteur `rules` ne signale rien, ce qui est attendu : son intérêt se mesure sur des PR contenant des bugs connus (benchmark).

Si le LLM est inaccessible, la commande s'arrête proprement (code 1) :

```text
Tous les reviewers ont échoué. Vérifier l'accès au LLM (clé du fournisseur, ex. GEMINI_API_KEY ;
Ollama : serveur lancé) et le détail dans review.md.
```

## Serveur MCP

Le module `mcp_server.py` expose la revue comme outil MCP, avec le SDK officiel `mcp` (version 2.x, où `FastMCP` s'appelle désormais `MCPServer`).

- **Outil `review_pr(pr_url, min_confidence=0.6, concurrency=3, judge=True)`** : lance la chaîne complète et renvoie le `ReviewReport` en sortie structurée (schéma JSON publié par le serveur).
- **Lecture seule** (`read_only_hint`) : le serveur ne publie jamais rien sur GitHub.
- Les erreurs (URL invalide, erreur GitHub, identifiants LLM manquants) remontent au client avec un message explicite.
- Configuration par variables d'environnement, comme la CLI, plus `REVIEWER_MODEL` (modèle) et `REVIEWER_CACHE_DIR` (cache).

Lancement en stdio :

```bash
uv run review-mcp
```

Ajout à Claude Code :

```bash
claude mcp add revue-de-code -e GITHUB_TOKEN=... -- uv --directory /chemin/vers/Agentic_code_review_agent run review-mcp
```

Ou dans la configuration JSON d'un client MCP (Claude Desktop, Zed…) :

```json
{
  "mcpServers": {
    "revue-de-code": {
      "command": "uv",
      "args": ["--directory", "/chemin/vers/Agentic_code_review_agent", "run", "review-mcp"],
      "env": { "GITHUB_TOKEN": "...", "LLM_PROVIDER": "rules" }
    }
  }
}
```

## Mesures de parallélisme

Sur `dask/dask#12800` (29 morceaux, contexte GitHub réel), avec `--provider fake --fake-latency 0.4` :

| Concurrence | Durée murale | Somme des durées | Accélération |
|---|---|---|---|
| 1 | 10,77 s | 10,77 s | ×1,00 |
| 3 | 3,77 s | 10,95 s | ×2,91 |
| 6 | 1,85 s | 10,71 s | ×5,80 |

La latence est simulée : avec un vrai LLM, les durées inégales et les limites de débit réduiront ce gain.

## Benchmark

15 PR étiquetées (9 bugs injectés en C/JS/Rust, une PR de démonstration étiquetée par deux relecteurs, 5 PR dask fusionnées comme pièges), appariement « même fichier, lignes à ± 3, même catégorie ». Résultats et limites détaillés dans [`bench/REPORT.md`](bench/REPORT.md).

| Moteur | Précision | Rappel | F1 |
|---|---|---|---|
| `rules` (sans LLM) | 0,62 | 0,32 | 0,42 |
| `fake` (plancher aléatoire) | 0,11 | 0,08 | 0,09 |

```bash
uv run python bench/build_cases.py   # construit bench/cases et bench/labels
uv run python bench/run_bench.py     # moteurs rules et fake + séquentiel vs parallèle (1, 3, 6)
```

## Développement

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -q
uv run pytest -m network      # test sur une vraie PR dask (réseau)
```

Les tests n'utilisent pas le réseau : GitHub est simulé avec `respx`, le LLM avec un faux client scriptable (`tests/fakes.py`).

```
src/reviewer/  fetch.py  orchestrator.py  reviewer.py  rules.py  simulated.py  judge.py  models.py  llm.py  report.py  cli.py  mcp_server.py  cache.py  benchmark.py
bench/         build_cases.py  run_bench.py  cases/  labels/  results/  REPORT.md
prompts/       reviewer.md  judge.md
tests/
```

## Sécurité

- Le contenu de la PR (diff, description, constats) est encadré comme **donnée non fiable** dans les prompts ; le code de la PR n'est jamais exécuté.
- Les secrets ne viennent que de l'environnement ; ils ne sont ni journalisés ni mis en cache.
- Rien n'est écrit sur GitHub sans `--post` **et** une confirmation explicite.

## Avancement

- [x] 1. Modèles, récupération de la PR, découpage
- [x] 2. Reviewer unique, JSON validé
- [x] 3. Reviewers en parallèle, gestion d'erreurs, mesures de temps
- [x] 4. Juge et Review Card
- [x] 5. CLI et README
- [x] 6. Serveur MCP
- [x] 7. Benchmark et [`bench/REPORT.md`](bench/REPORT.md)
