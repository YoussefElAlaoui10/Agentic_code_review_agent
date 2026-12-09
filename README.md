# Assistant agentique de revue de code

Relit une pull request GitHub et produit des **constats structurés** (bug, style, tests manquants, performance) avec sévérité, confiance et justification, regroupés dans une **Review Card**.

```
Fichiers modifiés ──► Orchestrateur ──► Reviewer 1..N (en parallèle) ──► Juge ──► Review Card
```

| Étape | Module | Rôle |
|---|---|---|
| Récupération | `fetch.py` | `GET /pulls/{n}` et `/pulls/{n}/files` (paginé), filtrage des lockfiles / fichiers générés / binaires, découpage des gros patchs par hunk sous un budget de tokens. |
| Orchestrateur | `orchestrator.py` | Décide quoi relire et quel contexte joindre à chaque morceau : fichier à la tête de la PR (entier, ou extrait centré sur les lignes modifiées), test associé, tests modifiés par la PR. Plus gros morceaux en premier. |
| Reviewers | `reviewer.py` | Un appel LLM par morceau, en parallèle (`asyncio.gather` + `Semaphore(N)`). Sortie JSON validée par Pydantic, une tentative de réparation, timeouts, retries avec backoff, gestion du 429. Un échec n'arrête jamais la revue. |
| Juge | `judge.py` | Fusionne les doublons, recalibre confiance et sévérité avec le diff sous les yeux, écarte ce qui est sous `--min-confidence`, trie par sévérité puis confiance. Chaque rejet est tracé avec son motif. |
| Review Card | `report.py` | Carte terminal (`rich`), `review.json`, `review.md`, groupés par catégorie ; option `--post` pour publier en commentaires sur la PR. |
| LLM | `llm.py` | Interface `LLMClient` : Anthropic (défaut) ou OpenAI, choisis par `LLM_PROVIDER` ; cache disque des réponses. |

Les prompts système sont dans [`prompts/reviewer.md`](prompts/reviewer.md) et [`prompts/judge.md`](prompts/judge.md) ; leur hash est consigné dans chaque rapport.

## Installation

Python 3.11+ et [uv](https://docs.astral.sh/uv/) :

```bash
uv sync                       # dépendances + outils de dev
uv sync --extra openai        # si on veut utiliser OpenAI
```

## Configuration

Toujours par variables d'environnement (jamais dans le code, jamais journalisées) ; `.env.example` liste les noms.

| Variable | Rôle |
|---|---|
| `GITHUB_TOKEN` | Lecture de la PR (sans token : 60 requêtes/heure). Avec `gh` : `export GITHUB_TOKEN=$(gh auth token)`. |
| `LLM_PROVIDER` | `anthropic` (défaut) ou `openai`. |
| `ANTHROPIC_API_KEY` | Clé Anthropic. Alternative : `ant auth login`, que le SDK lit automatiquement. |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | Pour OpenAI (le modèle est obligatoire : `--model` ou `OPENAI_MODEL`). |

PowerShell :

```powershell
$env:GITHUB_TOKEN = gh auth token
$env:ANTHROPIC_API_KEY = "…"
```

## Utilisation

```bash
uv run review https://github.com/dask/dask/pull/12803 --concurrency 3 --min-confidence 0.6 --model claude-opus-5-5
```

| Option | Défaut | Effet |
|---|---|---|
| `--concurrency`, `-c` | 3 | Nombre de reviewers (et d'appels du juge) en parallèle. |
| `--min-confidence` | 0.6 | Seuil sous lequel le juge écarte un constat. |
| `--model`, `-m` | `claude-opus-5-5` | Modèle (`claude-sonnet-5-5` coûte deux fois moins cher). |
| `--provider` | `$LLM_PROVIDER` | `anthropic` ou `openai`. |
| `--effort` | `medium` | Niveau d'effort (Anthropic). |
| `--judge / --no-judge` | juge actif | `--no-judge` : reviewers seuls (doublons fusionnés et seuil appliqués quand même). |
| `--out`, `-o` | `.` | Dossier de `review.json` et `review.md`. |
| `--cache / --no-cache`, `--cache-dir` | `.cache` | Cache disque des réponses GitHub et LLM (revues rejouables gratuitement). |
| `--ignore` | — | Motif glob supplémentaire à ignorer (répétable). |
| `--max-chunk-tokens` | 3000 | Budget par morceau de diff. |
| `--post` | désactivé | Publie la review en commentaires sur la PR, **après confirmation** (`--yes` pour l'automatiser). |
| `--fail-on` | `none` | Code de sortie 3 si un constat atteint cette sévérité (utile en CI). |
| `--quiet`, `--verbose` | — | Sans carte terminal / journal détaillé (début et fin de chaque reviewer). |

Codes de sortie : `0` succès, `1` erreur GitHub ou tous les reviewers en échec, `2` mauvaise utilisation, `3` seuil `--fail-on` atteint.

## Exemple d'exécution

> ⚠️ **Exemple simulé.** Aucune clé LLM n'était disponible au moment d'écrire ce README : la carte ci-dessous vient des tests (LLM factice) et montre le **format** de sortie, pas une vraie revue. À remplacer par un vrai run dès qu'une clé est disponible.

```text
$ uv run review https://github.com/o/r/pull/1
┌──────────────────────────────── Review Card ────────────────────────────────┐
│ https://github.com/o/r/pull/1                                               │
│ 3 constat(s) retenu(s) sur 4 · 1 écarté(s) · 0 morceau(x), 0 en échec · 0.0s│
└─────────────────────────────────────────────────────────────────────────────┘

Bugs (1)
┌──────────┬─────────────────┬──────────────────────────────────────────┬───────┐
│ Sév.     │ Emplacement     │ Constat                                  │ Conf. │
├──────────┼─────────────────┼──────────────────────────────────────────┼───────┤
│ élevée   │ pkg/core.py:3   │ Division par zéro                        │  0.90 │
│          │                 │ `total / count` plante si `count == 0`.  │       │
│          │                 │ → Retourner 0 si count vaut 0.           │       │
└──────────┴─────────────────┴──────────────────────────────────────────┴───────┘
…
Rapport écrit dans review.json et review.md
```

Sans identifiants LLM, la commande s'arrête proprement (code 1) :

```text
Tous les reviewers ont échoué. Vérifier les identifiants du LLM (`ant auth login` ou
ANTHROPIC_API_KEY ; OPENAI_API_KEY pour OpenAI) et le détail dans review.md.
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
claude mcp add revue-de-code -e GITHUB_TOKEN=... -e ANTHROPIC_API_KEY=... -- uv --directory /chemin/vers/Agentic_code_review_agent run review-mcp
```

Ou dans la configuration JSON d'un client MCP (Claude Desktop, Zed…) :

```json
{
  "mcpServers": {
    "revue-de-code": {
      "command": "uv",
      "args": ["--directory", "/chemin/vers/Agentic_code_review_agent", "run", "review-mcp"],
      "env": { "GITHUB_TOKEN": "...", "ANTHROPIC_API_KEY": "..." }
    }
  }
}
```

## Mesures de parallélisme

Sur `dask/dask#12800` (29 morceaux, contexte GitHub réel, **LLM simulé** à 0,3 s par appel) :

| Concurrence | Durée murale | Somme des durées | Accélération |
|---|---|---|---|
| 1 | 8,71 s | 8,71 s | ×1,00 |
| 3 | 2,99 s | 8,67 s | ×2,90 |
| 6 | 1,50 s | 8,71 s | ×5,79 |

Avec un vrai LLM, les durées inégales et les limites de débit réduiront ce gain ; il sera mesuré au benchmark.

## Développement

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -q
uv run pytest -m network      # test sur une vraie PR dask (réseau)
```

Les tests n'utilisent pas le réseau : GitHub est simulé avec `respx`, le LLM avec un faux client scriptable (`tests/fakes.py`).

```
src/reviewer/  fetch.py  orchestrator.py  reviewer.py  judge.py  models.py  llm.py  report.py  cli.py  mcp_server.py  cache.py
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
- [ ] 7. Benchmark et `bench/REPORT.md`
