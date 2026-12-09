# Benchmark report

Two questions, measured separately:

1. **Does the review find what a human reviewer found?** Precision, recall and
   F1 against hand-labelled defects, overall and per category.
2. **Does the parallelism pay?** Wall clock over the whole corpus at
   concurrency 1, 3 and 6.

Reproduce with:

```bash
uv run python bench/run_bench.py --repeats 3          # both tables
uv run python bench/run_bench.py --self-check         # validate the scorer
```

Everything replays from `bench/raw/cases/`, so no GitHub call is made and the
inputs cannot drift.

---

## 1. Corpus

Twenty merged pull requests from [dask/dask](https://github.com/dask/dask),
chosen because they change Python source and carry real inline review comments.

**Each case is a (pull request, reviewed revision) pair, not the merged diff.**
This matters more than it sounds. A review comment is written against the push
that existed at the time, and in a healthy project most comments are addressed
before merge. Labelling the merged diff from those comments would produce ground
truth that the code no longer satisfies — recall would be capped below 1 by
construction, and the benchmark would be measuring nothing. So for each pull
request the benchmark uses `original_commit_id` (the revision a comment was
written on), takes the revision carrying the most top-level comments, rebuilds
its diff with `compare/{base}...{revision}`, and keeps only the comments written
on that same revision. Diff and comments then describe the same code.

| PR | Title | +lines | files | comments | labels | excluded |
|---|---|---:|---:|---:|---:|---:|
| [#11697](https://github.com/dask/dask/pull/11697) | array: Never share buffers after compute() | 156 | 6 | 3 | 3 | 0 |
| [#11769](https://github.com/dask/dask/pull/11769) | Allow unknown chunks in blockwise adjust_chunks | 5 | 1 | 1 | 1 | 0 |
| [#11869](https://github.com/dask/dask/pull/11869) | Avoid always parsing list inputs to isin as object | 15 | 1 | 1 | 1 | 0 |
| [#11887](https://github.com/dask/dask/pull/11887) | Fix persisting multiple DFs at the same time | 31 | 3 | 4 | 3 | 1 |
| [#11956](https://github.com/dask/dask/pull/11956) | Fix dtype preservation in str.split for pyarrow | 22 | 2 | 3 | 3 | 0 |
| [#11965](https://github.com/dask/dask/pull/11965) | CreateOverlappingPartitions: before/after names | 43 | 2 | 3 | 2 | 1 |
| [#12079](https://github.com/dask/dask/pull/12079) | Numpy 2.2 updates for cov function with tests | 189 | 6 | 2 | 2 | 0 |
| [#12103](https://github.com/dask/dask/pull/12103) | Fix reify for sparse arrays without `__len__` | 156 | 4 | 1 | 0 | 1 |
| [#12104](https://github.com/dask/dask/pull/12104) | Use shard shape as the default chunk shape | 31 | 2 | 2 | 1 | 1 |
| [#12106](https://github.com/dask/dask/pull/12106) | Integer multiple of shard shape when rechunking | 97 | 2 | 3 | 3 | 0 |
| [#12118](https://github.com/dask/dask/pull/12118) | Handle builtins in dask.array.cumreduction | 6 | 1 | 1 | 1 | 0 |
| [#12119](https://github.com/dask/dask/pull/12119) | Fix ufunc in dask.array.cumreduction | 31 | 2 | 3 | 2 | 1 |
| [#12181](https://github.com/dask/dask/pull/12181) | Refactor: Bag module improvement | 49 | 1 | 5 | 0 | 5 |
| [#12185](https://github.com/dask/dask/pull/12185) | Handle empty concat edge cases | 19 | 1 | 4 | 1 | 3 |
| [#12221](https://github.com/dask/dask/pull/12221) | Better CPU affinity detection | 138 | 4 | 1 | 0 | 1 |
| [#12297](https://github.com/dask/dask/pull/12297) | Add nout mismatch TypeError for gh-12295 | 34 | 2 | 3 | 2 | 1 |
| [#12309](https://github.com/dask/dask/pull/12309) | Support hdf5 parallel writing with HDF5 VDS | 187 | 2 | 9 | 7 | 1 |
| [#12348](https://github.com/dask/dask/pull/12348) | Fix cholesky decomposition for complex dtype | 22 | 2 | 1 | 1 | 0 |
| [#12429](https://github.com/dask/dask/pull/12429) | Add type annotations for chunks parameter | 9 | 3 | 6 | 4 | 2 |
| [#12453](https://github.com/dask/dask/pull/12453) | Explicit static type annotations for chunks | 13 | 2 | 9 | 5 | 1 |
| **20** | | **1253** | **49** | **65** | **42** | **19** |

### Labelling protocol

Labels were written by the project authors by reading each reviewed revision's
diff next to the human comments on that revision. They are **our** labels, not a
maintainer's: dask's reviewers wrote the comments, we decided which comments
become expected findings and in what category.

A comment becomes a label when it **asserts or implies that something in the
added lines should change**, including a GitHub `suggestion` block. Category is
assigned by a fixed rule, so the taxonomy does not drift case by case:

| The comment says | Category |
|---|---|
| the code produces wrong behaviour, misses a case, or handles the wrong type | `bug` |
| a type annotation, name, redundancy, dead code or missing explanation | `style` |
| behaviour is untested, a test is duplicated, or a test checks the wrong thing | `test` |
| the code does needless work, or work that scales badly | `perf` |

Nineteen comments were deliberately **not** labelled. Each exclusion is recorded
in its label file with a reason, so the decisions can be argued with rather than
being invisible:

| Reason | n | Why |
|---|---:|---|
| `value-objection` | 5 | objects to the change being made at all ("is it worth a PR?"), identifying nothing wrong with the code |
| `formatter` | 3 | trailing whitespace; the reviewer prompt forbids reporting what a formatter fixes, so scoring these would penalise the tool for obeying its instructions |
| `question` | 3 | asserts no defect ("What leads mypy to believe this?") |
| `not-in-diff` | 3 | anchored on a context line, which no added-line finding can match |
| `out-of-scope` | 2 | about another repository, or project policy |
| `withdrawn` | 2 | the reviewer withdrew it in the same comment ("in which case ignore this") |
| `enhancement` | 1 | asks for a new parameter; a feature request, not a defect |

Label distribution: **bug 12, style 22, test 6, perf 2**. By severity: high 3,
medium 20, low 19. Two labels come from an automated reviewer (GitHub Copilot)
rather than a person, and are marked `human-bot`.

Three properties of the label set are enforced by tests in
`tests/test_scoring.py`, not by inspection: every label parses and carries a
note, every exclusion carries a reason, and **no two labels in a file collide
under the matching rule**. That last test found a real problem — two `style`
labels at `core.py:3470` and `core.py:3473-3477` in #12453 were within the ±3
tolerance, so one finding could have satisfied either and the score would have
been ambiguous. They are now one label covering the whole signature.

---

## 2. Review quality

### Matching rule

A finding is a true positive when it is on the **same file**, its line range
**overlaps the label's within ±3 lines**, and the **category matches**. Two
additions the rule does not state but which decide whether the numbers mean
anything:

- **One-to-one.** Each label is claimed by at most one finding and vice versa.
  Without this, three findings on one line would each count as a true positive
  and precision would be inflated.
- **Greedy by confidence.** When two findings could claim one label, the more
  confident wins and the other is counted as a false positive.
- A finding with **no line range** is never a true positive. Counting it would
  reward vagueness.

### Results

```
provider: offline fake model (no credentials configured)

overall: P=0.000 R=0.000 F1=0.000  (tp=0 fp=0 fn=42)
  bug    P=0.000 R=0.000 F1=0.000 support=12
  style  P=0.000 R=0.000 F1=0.000 support=22
  test   P=0.000 R=0.000 F1=0.000 support=6
  perf   P=0.000 R=0.000 F1=0.000 support=2
```

**These zeros are not a result, and must not be read as one.** No model is
configured in this environment, so the offline stand-in produced no findings:
zero true positives, zero false positives, forty-two misses. The quality table
measures a language model, and there is no language model here.

What *is* established is that the measurement works. `--self-check` scores four
synthetic oracles with known answers against the real 42 labels:

| Oracle | TP | FP | FN | Precision | Recall | F1 | Expected |
|---|---:|---:|---:|---:|---:|---:|---|
| `perfect` — one finding exactly on each label | 42 | 0 | 0 | 1.000 | 1.000 | 1.000 | P=1, R=1 ✓ |
| `shifted` — every finding 3 lines off | 42 | 0 | 0 | 1.000 | 1.000 | 1.000 | P=1, R=1 ✓ |
| `far_off` — every finding beyond any label | 0 | 42 | 42 | 0.000 | 0.000 | 0.000 | P=0, R=0 ✓ |
| `noisy` — perfect plus one spurious per case | 42 | 17 | 0 | 0.712 | 1.000 | 0.832 | recall 1, precision down |

The tolerance behaves at its boundary, one-to-one matching holds, and precision
degrades by exactly the injected noise. Building these oracles exposed a subtlety
worth recording: shifting a finding by a *fixed* ten lines still produced three
true positives, because a shifted finding can land on a **neighbouring** label
(`bug` at 3889 shifted by 7 falls within tolerance of `bug` at 3893). That is the
rule behaving correctly on a corpus with clustered labels; the oracle now moves
findings beyond every label instead.

To fill the quality table, configure a provider and re-run the same command:

```bash
export REVIEWER_ENDPOINTS="http://ep1:8000,http://ep2:8000"
export REVIEWER_MODEL="gemma-4-26b-a4b"
uv run python bench/run_bench.py --repeats 3
```

The LLM cache makes the second run of any configuration free and offline, so
results stay reproducible.

---

## 3. Parallel scaling

Whole corpus, 20 cases, 49 chunks, median of 3 runs. The cache is **disabled**
for this table: a warm cache answers from disk in microseconds, so the numbers
would measure file reads rather than the scheduler. With no model configured the
per-call cost is a simulated 100 ms (`--fake-latency`), which is a real `await`,
so the concurrency is measured honestly — but the speedup describes **the
orchestrator, not a model's throughput**.

| Mode | Concurrency | Wall clock | Stdev | Speedup | Efficiency | Peak overlap |
|---|---:|---:|---:|---:|---:|---:|
| sequential | 1 | 7.29 s | 0.002 s | 1.00× | 100 % | 1 |
| parallel | 3 | 4.69 s | 0.002 s | 1.55× | 52 % | 3 |
| parallel | 6 | 4.31 s | 0.002 s | 1.69× | 28 % | 6 |

### Why 1.69× and not 6×

Not a scheduler defect — a property of this workload, and it is worth being
precise about rather than apologising for.

Per case the pipeline makes **two serial model calls** (the orchestrator's
planning call, then the judge's re-scoring call) around **N parallel chunk
reviews**. Across the corpus that is 40 serial calls and 49 parallelisable ones:
a serial fraction of **45 %**, so Amdahl's law caps the speedup at

```
(40 + 49) / 40 = 2.23×
```

The measured 1.69× is **76 % of that ceiling**. The remaining gap is the median
case having only **2 chunks**: a semaphore of 6 cannot find six things to do in a
two-chunk pull request, which is why 3 → 6 buys so little.

The orchestrator itself scales well when there is work to spread. Measured on a
single pull request with 18 chunks and the same simulated latency:

| Concurrency | Wall clock | Speedup | Efficiency |
|---:|---:|---:|---:|
| 1 (sequential) | 2.77 s | 1.00× | 100 % |
| 3 | 0.95 s | 2.91× | 97 % |
| 6 | 0.48 s | 5.74× | 96 % |

So the honest statement is: **the fan-out is efficient per pull request (96 % at
concurrency 6) and the corpus-level figure is dominated by small pull requests
plus two serial calls per case.** The lever that would move the corpus number is
not a wider semaphore but overlapping the serial stages — reviewing the next case
while the current one is being judged, or planning once for a batch.

An event-loop watchdog ticking every 10 ms never observed a stall above 2 ms
during these runs, which is the direct evidence that no blocking call is running
on the loop.

---

## 4. Qualitative comparison with the human review

Reading all 65 inline comments is where the most useful findings came from, and
several of them are uncomfortable for the tool.

**Half of what human reviewers write is `style`, and the reviewer prompt tells
the model not to.** Of 42 labels, 22 are `style` and most of those are typing:
`Any` instead of a concrete type, bare `# type: ignore` without an error code,
`str` where `Literal["auto"]` is meant. Two of the twenty pull requests (#12429,
#12453) are *entirely* typing reviews. Meanwhile `prompts/reviewer.md` says "do
not report style preferences a formatter or linter already enforces" and "report
nothing rather than something speculative". Recall on `style` will therefore be
structurally low, and that is a deliberate trade, not an accident: a reviewer bot
that argues about annotations on every pull request gets muted. The report should
be read with `bug` recall as the primary number and `style` recall as a measure
of how aggressive the prompt is.

**Roughly one comment in eight cannot be produced from a diff at all.** Five
comments (all of #12181, a Bag refactor) object to the change being worth making:
*"Perhaps slightly more readable, but is it worth a PR?"*. Judging that needs
project priorities, not code. Three more are questions — *"This is tested?"*,
*"What leads mypy to believe this?"* — and a reviewer agent cannot ask a question;
it must assert or stay silent. Three are anchored on context lines the tool is
forbidden to comment on. **Eleven of 65 comments are unreachable by design**, and
no amount of prompt work changes that.

**Five of twenty pull requests have zero labels.** On a well-reviewed project a
merged change often has nothing left to find, or only value objections. A
benchmark built on merged pull requests therefore has a low base rate, around
**0.86 labels per chunk**, and precision matters far more than recall: the
dominant failure mode in production is commenting on clean code.

**The findings a tool should realistically get are the pattern-shaped ones**, and
they are genuinely present in this corpus:

- a leftover `print(args)` shipped in a public function (#12309);
- `**kwargs` accepted and then silently discarded instead of being forwarded
  (#12309) — the highest-severity label in the set;
- `zip(...)` without `strict=True` over sequences expected to be the same
  length, twice, in two different pull requests (#12106, #11887);
- a cache token built from the parent's name, so it is not unique to the object
  it keys (#11965);
- a weakref called twice in one comprehension, where the referent can be
  collected between the check and the use (#11887).

Each is local, visible in the added lines, and expressible with a quoted
justification — exactly the shape the reviewer prompt asks for. If the tool
cannot find these with a real model, the prompt is wrong; if it finds these and
stays quiet elsewhere, it is behaving as designed.

**Two of the twenty pull requests already had an automated reviewer** (GitHub
Copilot). Its four comments split exactly along the line this project's judge
exists to draw: one real defect (the double weakref call) and three
trailing-whitespace nits. That is the noise profile `--min-confidence` and the
judge's `drop` verdict are there to filter, observed in the wild rather than
assumed.

---

## 5. Limitations

- **The quality table is empty.** It needs a configured model; everything else
  in this report stands on its own.
- **The labels are ours.** Two annotators would disagree on category for several
  of them — is a wrong type annotation `style` or `bug`? The rule in §1 is
  applied consistently, but it is a choice, and no inter-annotator agreement was
  measured.
- **One repository, one language.** All twenty cases are dask/dask Python. The
  skip-list and the chunker handle other languages, but nothing here measures
  them.
- **Merged pull requests are a biased sample.** They were accepted, so they
  contain fewer defects than the average pull request a reviewer bot would see.
- **One revision per pull request.** Comments written on other pushes are kept
  in the case file under `comments_other_revisions` but not scored, because they
  describe code the benchmarked diff does not contain.
- **Corpus-level speedup understates the orchestrator.** The 1.69× figure is
  bounded by small pull requests and two serial calls per case, as §3 quantifies;
  the per-pull-request figure is 5.74× at concurrency 6.
