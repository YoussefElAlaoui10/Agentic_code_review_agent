# Agentic code review

An agentic code-review assistant: it fetches a GitHub pull request, reviews its
changed files **in parallel**, and passes every candidate finding through a
**judge agent** that merges duplicates, re-scores confidence against the diff,
and drops what a maintainer would not act on.

```
Changed files ──► Orchestrator agent ──► Reviewer 1..N (parallel) ──► Judge agent ──► Review card
```

Two stages are agentic. The **orchestrator** decides which chunks deserve a
reviewer and what context each one needs (the full file at the head ref, the
matching test file). The **judge** sees each finding next to the diff lines it
points at and re-scores it, which is the part that cannot be done with string
operations.

## Requirements

- Python **3.11+** (developed on the 3.12 that `uv` installs; pinned in `.python-version`)
- [`uv`](https://docs.astral.sh/uv/) for the environment

```bash
uv sync --extra dev      # creates .venv from uv.lock and installs the package
```

`uv.lock` is committed, so the environment is byte-identical on another machine.

## Quick start

No credentials are needed to see the pipeline run: with nothing configured the
tool uses an **offline fake client** and says so loudly, because an offline run
is not a review.

```bash
uv run reviewer review https://github.com/dask/dask/pull/12224 \
    --concurrency 3 --min-confidence 0.6
```

```
provider: offline fake model (no credentials configured; set REVIEWER_ENDPOINTS,
ANTHROPIC_API_KEY or OPENAI_API_KEY)  ·  model: fake-model
No model configured, so the offline fake client is in use and the findings below are not
a real review.
╭──────────────────────────────────── Code review ─────────────────────────────────────╮
│ https://github.com/dask/dask/pull/12224                                              │
│ 0 finding(s) from 0 candidates  ·  2 file(s), 2 chunk(s)  ·  model fake-model        │
╰──────────────────────────────────────────────────────────────────────────────────────╯

No finding above the confidence threshold (0.60).

                               Pipeline
┏━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ stage  ┃  time ┃ detail                                             ┃
┡━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ fetch  │ 1.28s │ 2 file(s), 0 skipped                               │
│ plan   │ 0.00s │ 2 chunk(s)                                         │
│ review │ 0.00s │ concurrency 3, peak overlap 1, summed 0.00s (0.9x) │
│ judge  │ 0.00s │ 0 -> 0 merged -> 0 published                       │
│ total  │ 1.29s │ 3606 tokens                                        │
└────────┴───────┴────────────────────────────────────────────────────┘
```

With a model configured the card fills in. This is the shape of a populated
review, reproduced from the end-to-end test:

```
Bugs (2)
  !! app/cache.py:12  high  conf 0.92
      Lock released outside a finally
      `self._lock.acquire()` at line 12 has no matching finally, so a raise in the
      body leaves it held
      -> use `with self._lock:`
  !! app/fetcher.py:2  high  conf 0.88
      Mutable default argument
      `seen=[]` is evaluated once at definition and shared across calls
      -> default to None
```

Each run also writes `review.json` (the `ReviewReport` model, verbatim) and
`review.md` (a summary table plus the findings grouped by category).

## Connecting a model

The client is chosen from the environment. Anthropic and any
OpenAI-compatible server are supported; several endpoints are round-robined so
N parallel reviewers reach N servers instead of queueing on one.

```bash
# the course's endpoints, or any vLLM / llama.cpp fleet
export REVIEWER_ENDPOINTS="http://ep1:8000,http://ep2:8000,http://ep3:8000"
export REVIEWER_MODEL="gemma-4-26b-a4b"

# a single local server (the course's USB-key llama.cpp build)
export REVIEWER_ENDPOINTS="http://127.0.0.1:8002/v1"
export REVIEWER_MODEL="Ling-3.0-tiny"

# Anthropic
export ANTHROPIC_API_KEY="sk-ant-..."
export REVIEWER_MODEL="claude-sonnet-5-5"

# any OpenAI-compatible provider (Groq, Mistral, OpenRouter, GitHub Models, ...)
export REVIEWER_BASE_URL="https://api.groq.com/openai/v1"
export REVIEWER_API_KEY="..."
```

`reviewer providers` prints which provider the current environment resolves to
and which variables are set — without printing any value.

| Variable | Meaning |
|---|---|
| `REVIEWER_PROVIDER` | force one of `anthropic`, `openai`, `course`, `fake` |
| `REVIEWER_ENDPOINTS` | comma/space separated OpenAI-compatible base URLs |
| `REVIEWER_BASE_URL` | a single base URL |
| `REVIEWER_MODEL` | model name sent to the provider |
| `REVIEWER_API_KEY` | bearer token for an OpenAI-compatible endpoint |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | provider keys |
| `GITHUB_TOKEN` | 60 → 5000 requests/hour; required for private repositories |
| `REVIEWER_CACHE_DIR` | where GitHub and LLM responses are cached |

Secrets are read from the environment only. They never enter a cache key, a log
line, or an exception message — provider error bodies are redacted before they
are shown.

## Usage

```bash
# a pull request, by URL or short form
uv run reviewer review dask/dask#12224

# a local diff: no network, no token
git diff > change.patch && uv run reviewer review change.patch

# the sequential baseline, for the speedup comparison
uv run reviewer review dask/dask#12224 --sequential

# tighter filtering, more reviewers in flight
uv run reviewer review dask/dask#12224 -c 6 --min-confidence 0.75

# skip extra paths (added to the defaults; --replace-skips to replace them)
uv run reviewer review dask/dask#12224 --skip-glob '**/docs/**'

# deterministic planner / no judge re-scoring, to isolate a stage
uv run reviewer review dask/dask#12224 --no-plan --no-rescore

# machine-readable
uv run reviewer review dask/dask#12224 --format json --no-files

# CI gate: exit 1 when a high-severity finding survives
uv run reviewer review dask/dask#12224 --fail-on-high
```

### Posting to GitHub

`--post` is the only option that writes anything. It is **off by default**,
shows exactly what would be sent, and asks for confirmation:

```bash
uv run reviewer review dask/dask#12224 --post
```

The payload is always `event: COMMENT` — the tool never approves a pull request
or requests changes on a human's behalf. `--yes` skips the prompt and has to be
passed deliberately.

## How it works

| Module | Responsibility |
|---|---|
| `fetch.py` | `GET /pulls/{n}/files`, paginated; skip-globs; unified-diff parsing; chunking under a token budget |
| `orchestrator.py` | the planning agent, then `asyncio.gather` bounded by a `Semaphore`; timings and overlap |
| `reviewer.py` | one LLM call per chunk; JSON recovery; one repair retry; diff-grounded validation |
| `judge.py` | merge duplicates, re-score against the diff, filter, sort |
| `llm.py` | `LLMClient` with caching, retries, backoff; Anthropic, OpenAI-compatible, round-robin, fake |
| `report.py` | the review card: terminal, `review.json`, `review.md`, GitHub payload |
| `models.py` | the Pydantic v2 data model; the only place LLM output becomes typed |
| `cache.py` | content-addressed disk cache shared by `fetch` and `llm` |
| `mcp_server.py` | the MCP server: `review_pr` and `reviewer_status`, read-only |

Prompts live in `prompts/*.md`, not in the source, so they can be tuned without
touching code: `reviewer.md`, `orchestrator.md`, `judge.md`.

Three details that carry most of the quality:

- **The diff is annotated with real line numbers** before it reaches the model.
  Shown only `+`/`-` markers, a model invents line numbers.
- **A finding whose line the chunk never touched is dropped.** Within three
  lines it is snapped to the nearest changed line; further away it is reviewing
  code it was not shown. This is the largest single source of false positives.
- **The judge is bounded.** Verdicts are matched back by fingerprint, so
  anything it invents, renames, re-files or returns twice is discarded, and a
  model failure degrades the review to the reviewers' own scores.

## MCP server

The same engine is exposed as an MCP server, so an editor or an agent can call
it instead of the terminal:

```bash
uv run reviewer-mcp          # stdio
```

Two tools: `review_pr(pr_url, min_confidence=0.6, concurrency=3, model=None)`
returns the report as structured output plus a markdown rendering, and
`reviewer_status()` reports which provider is configured without revealing any
value. `mcp.example.json` is a ready editor configuration.

**There is deliberately no posting tool.** An MCP tool is called by an agent and
the human does not approve each call, so exposing a GitHub write there would let
comments land on a pull request without anyone deciding to send them. Posting
stays in the CLI, behind `--post` and a confirmation prompt.

On the SDK: the brief says FastMCP, which is what this class was called in
`mcp` 1.x. In 2.x it is `MCPServer` with the same decorator API, and 2.3.0 is
what `uv.lock` pins. The import accepts either name, so the module builds
against both majors.

## Tests

```bash
uv run pytest               # 324 tests, no network, no subprocesses
uv run pytest -m network    # acceptance test against a real dask/dask PR
uv run pytest -m subprocess # MCP stdio handshake with the official client
uv run ruff check .
```

The default run never touches the network: GitHub is mocked with `respx` and the
model is the fake client. The `network` and `subprocess` markers are excluded by
`addopts`, so a real API call or a spawned interpreter has to be asked for.

`tests/test_suite_hygiene.py` guards the failure modes that make tests *vanish*
rather than fail — a silently uncollected test is worse than a red one, because
the suite stays green and nobody looks.

Four bugs were found by the suite during development and are now
regression-covered:

- an inverted line range (`line_end < line_start`) was "repaired" to a single
  line, because the swap assigned `line_start` before reading it;
- a confidence of `1.5` was read as a percentage and became `0.015`, and
  `confidence: true` was silently coerced to maximum confidence — a meaningless
  value that would then survive every filter;
- `REVIEWER_CACHE_DIR` was read once at import, so the suite wrote into the
  developer's real cache and read stale entries back: one test cached a `200`
  for a pull request and a later test expecting a `404` saw the cached `200`;
- five test classes carried a class-level `@respx.mock`, which silently removes
  the whole class from collection. Thirty-seven tests — including the fetcher's
  pagination, caching and token-non-leak checks — had never run while the suite
  reported green. They are now written with the `respx_mock` fixture, and a
  hygiene test fails if the decorator reappears on a class.

Caching makes repeated runs free and offline. After one run, the same review
replays from disk with no network and no token — which is what keeps the
benchmark reproducible and cheap.

## Benchmark

Twenty merged dask/dask pull requests, hand-labelled from the inline comments
their human reviewers actually left, with 42 expected findings and 19 documented
exclusions. `bench/REPORT.md` has the corpus, the labelling protocol, the
results and a qualitative comparison with the human review.

```bash
uv run python bench/run_bench.py --repeats 3   # quality + scaling tables
uv run python bench/run_bench.py --self-check  # validate the scorer itself
```

Each case is a **(pull request, reviewed revision)** pair rather than the merged
diff: review comments are written against an earlier push and most are fixed
before merge, so labelling the merged diff would cap recall below 1 by
construction.

Headline numbers: corpus-level speedup **1.69×** at concurrency 6 against a
45 % serial fraction (Amdahl ceiling 2.23×, so 76 % of what is achievable),
while a single 18-chunk pull request reaches **5.74× at 96 % efficiency**. The
quality table needs a configured model; with none, it is honestly all zeros and
the report says so.

## Status

All seven milestones of the brief are done: models and fetcher, a single
validated reviewer, parallel reviewers with error handling and timings, the
judge and the review card, the CLI, the MCP server, and the labelled benchmark
with `bench/REPORT.md`.
