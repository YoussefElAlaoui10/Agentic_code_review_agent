# Agent de revue de code agentique

Assistant qui revoit une pull request GitHub et produit des **constats structurés** (bug, style, test, perf) avec sévérité, confiance et justification.

```
Fichiers modifiés ──► Orchestrateur ──► Reviewer 1..N (en parallèle) ──► Juge ──► Carte de revue
```

1. **Récupération** (`src/reviewer/fetch.py`) : `GET /repos/{owner}/{repo}/pulls/{n}/files`, paginé, avec cache disque et backoff exponentiel (429, 403 de quota, 5xx). Les verrous, fichiers générés ou embarqués et binaires sont ignorés (liste de motifs configurable). Les gros patchs sont découpés en morceaux sous un budget de tokens (`src/reviewer/diff.py`), avec un avertissement explicite quand un hunk est coupé.
2. **Orchestrateur** (`orchestrator.py`) : décide quoi revoir et avec quel contexte : fichier complet à la révision de la PR, fichier de test lié, et si ce test est modifié par la PR. La politique est déterministe, donc reproductible et gratuite. Il lance un reviewer par morceau.
3. **Reviewers** (`reviewer.py`) : en parallèle avec `asyncio.gather` et `asyncio.Semaphore(concurrency)`. Chaque reviewer est une courte boucle d'agent avec deux outils (`read_file`, `search_repo`) et un nombre d'itérations borné. Il ne renvoie que du JSON validé par Pydantic.
   - Délais et réessais avec backoff (429, erreurs passagères).
   - Une seule réparation de JSON invalide, puis abandon avec avertissement.
   - Un fichier en échec ne fait jamais échouer toute la revue.
4. **Juge** (`judge.py`) :
   - fusionne les doublons (même fichier, lignes qui se recouvrent, justification proche) ;
   - réévalue chaque constat par LLM au vu du diff ;
   - écarte ce qui est sous `--min-confidence` (0.6 par défaut) et trie par sévérité puis confiance.

   Chaque rejet est motivé dans `dropped[]`.
5. **Carte de revue** (`report.py`) : terminal (rich), `review.json` et `review.md` groupés par catégorie. Avec `--post`, publication en commentaires de revue sur la PR, toujours après confirmation.

Les prompts système sont dans `prompts/reviewer.md` et `prompts/judge.md`. Le contenu de la PR y est traité comme une **donnée non fiable**, encadrée par des délimiteurs, jamais comme des instructions.

## Installation

```bash
uv sync                      # Python 3.11+, crée .venv
uv sync --extra openai       # optionnel : fournisseur OpenAI
```

## Configuration

Variables d'environnement, jamais journalisées (voir `.env.example`) :

| Variable | Rôle |
|---|---|
| `ANTHROPIC_API_KEY` | Clé Claude. Ou bien `ant auth login`, que le SDK lit automatiquement. |
| `LLM_PROVIDER` | `anthropic` (défaut), `openai`, `ollama` (modèle local) ou `mock` |
| `OPENAI_API_KEY` | si `LLM_PROVIDER=openai` |
| `GITHUB_TOKEN` | Optionnel pour une PR publique (60 requêtes/h sans). Requis pour `search_repo` et `--post`. |
| `OLLAMA_HOST` | Adresse d'Ollama, `http://localhost:11434` par défaut |
| `OLLAMA_NUM_CTX` | Fenêtre de contexte allouée au modèle local (32768 par défaut) |
| `OLLAMA_THINK` | `1` pour activer le raisonnement des modèles qui en ont un (plus lent) |
| `REVIEWER_CACHE_DIR` | Cache disque, `.cache` par défaut ; `off` pour le désactiver. |

Le modèle par défaut est `claude-opus-5-5`, avec un effort `medium`. Le repli serveur en cas de refus (`fallbacks="default"`) est activé ; il n'a aucun effet sur un modèle qui ne le prend pas en charge.

### Modèle local (sans clé, sans coût)

Les modèles ouverts de Hugging Face tournent en local avec [Ollama](https://ollama.com). Le modèle par défaut est `qwen3.5:9b` (6,6 Go en Q4, entièrement sur une GPU de 16 Go).

```bash
winget install Ollama.Ollama        # ou https://ollama.com/download
ollama pull qwen3.5:9b
uv run review https://github.com/dask/dask/pull/12803 --provider ollama
# Juge plus grand (MoE : beaucoup de paramètres, peu d'actifs par token)
uv run review <url> --provider ollama --judge-model qwen3.5:35b-a3b --timeout 600
```

Avec un modèle local, la température est fixée à 0 et la sortie est contrainte par le schéma JSON exact attendu (reviewer ou juge). Le parallélisme aide moins qu'avec une API, car les reviewers partagent la même GPU.

## Utilisation

```bash
# Revue d'une PR GitHub
uv run review https://github.com/dask/dask/pull/12803 --concurrency 3 --min-confidence 0.6 --model claude-opus-5-5

# Hors ligne : un diff local et le dossier du dépôt après changement
uv run review --diff mon.diff --repo chemin/du/depot

# Démonstration sans clé : règles heuristiques à la place du LLM (ce n'est pas une vraie revue)
uv run review https://github.com/dask/dask/pull/12803 --provider mock

# Publier sur la PR (demande confirmation, exige GITHUB_TOKEN)
uv run review https://github.com/owner/repo/pull/N --post
```

Options utiles : `--judge-provider` et `--judge-model` (un autre modèle pour le juge), `--judge-context` (extrait du fichier pour le juge), `--judge-mode moyenne` (confiance = moyenne relecteur/juge au lieu d'un rejet direct), `--timeout` (délai par appel LLM), `--out` (dossier de sortie, `out/` par défaut), `--no-judge-llm` (fusion et filtre sans réévaluation LLM), `--no-cache`, `-v`.

### Exemple d'exécution

Voici une exécution réelle sur dask/dask#12803 en mode `mock`. Aucune clé d'API n'était configurée ; le mock ne trouve rien sur cette PR :

```
Mode mock : règles heuristiques, aucun LLM n'est appelé.
┌──────────────────────────────── Carte de revue ─────────────────────────────────┐
│ `has_keyword` to handle unresolved types in keyword detection                   │
│ https://github.com/dask/dask/pull/12803                                         │
│ modèle : mock-heuristique · prompts : 2026-12-09 · seuil de confiance : 0.60    │
│ 2 fichier(s) modifié(s), 0 ignoré(s), 2 tâche(s) (0 en échec) · 0 constat(s)    │
│ bruts → 0 publié(s), 0 écarté(s)                                                │
│ durée 1.8s (récupération 1.8s, revue 0.0s, juge 0.0s) · concurrence 3 · ...     │
└─────────────────────────────────────────────────────────────────────────────────┘
Aucun constat au-dessus du seuil.
Écrit : out\dask-12803\review.json et out\dask-12803\review.md
```

Une exécution avec Claude sur une vraie PR reste à faire : elle demande une clé d'API et coûte des tokens.

## Serveur MCP

```bash
uv run review-mcp          # transport stdio
```

Il expose l'outil `review_pr(pr_url, min_confidence=0.6)`, qui renvoie le `ReviewReport` en sortie structurée. Il utilise `MCPServer` du SDK officiel `mcp` 2.x, le nouveau nom de FastMCP. Le fournisseur se choisit avec `LLM_PROVIDER`, le modèle avec `REVIEWER_MODEL` et la concurrence avec `REVIEWER_CONCURRENCY`. Exemple de configuration pour un client MCP :

```json
{"mcpServers": {"revue-de-code": {"command": "uv", "args": ["run", "--directory", "<chemin du dépôt>", "review-mcp"]}}}
```

### Outils de code pour les reviewers (MCP)

```bash
uv run review-tools-mcp --root <dossier du dépôt>   # serveur d'outils, transport stdio
uv run review --diff changes.diff --repo ./repo --provider ollama --mcp-tools
```

Le serveur `outils-de-code` expose, en lecture seule et sans sortir de la racine : `read_file` (avec `start_line`/`end_line`), `search_repo`, `find_definition` (C, JS/TS, Rust, Python), `find_references` et `list_dir`. Avec `--mcp-tools`, chaque revue lance ce serveur et les reviewers deviennent des clients MCP : ils découvrent les outils (`list_tools`), le modèle les appelle via `tool_calls` (noms contraints par le schéma) et le reviewer les exécute (`call_tool`). Sans l'option, les reviewers gardent leurs deux outils intégrés. L'option est réservée au mode local, car le serveur a besoin du dépôt sur disque. Tout autre client MCP peut aussi utiliser ce serveur.

## Format de sortie

`review.json` contient un `ReviewReport` : `pr_url`, `findings[]`, `dropped[]` (avec motif), `skipped_files[]`, `warnings[]`, `stats` (appels LLM, tokens) et `timings` (par étape et par tâche). Chaque constat :

```json
{
  "file": "dask/utils.py", "line_start": 1898, "line_end": 1905,
  "severity": "high", "category": "bug", "title": "…",
  "justification": "…", "suggestion": "…", "confidence": 0.8
}
```

## Développement

```bash
uv run pytest -q            # tests sans réseau (GitHub et LLM simulés)
uv run ruff check . && uv run ruff format --check .
uv run mypy                 # mode strict
```

## Reproductibilité et limites

- **Température** : les modèles Claude actuels (Opus 5.5) n'acceptent pas de température ; les modèles locaux tournent à température 0. La reproductibilité passe par le cache disque des réponses (clé : modèle et prompts) et par la version des prompts inscrite dans chaque rapport.
- **Orchestrateur** : sa planification est déterministe, pas un appel LLM.
- **OpenAI** : l'implémentation existe mais n'a pas été testée contre l'API réelle.
- **`search_repo`** : utilise la recherche de code GitHub, qui exige `GITHUB_TOKEN`.

## Codes d'entraînement

Le dossier `targets/` contient trois projets sous licence MIT (LittleJS, cJSON, tiny2d), dans lesquels le benchmark injecte des bugs connus. Voir [`targets/README.md`](targets/README.md) et [`bench/`](bench/).
