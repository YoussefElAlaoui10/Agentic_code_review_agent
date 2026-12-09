#!/usr/bin/env python3
"""Write bench/labels/*.json from the hand-labelled table below.

Every entry was produced by reading the reviewed revision's diff next to the
human inline comments on that same revision. The protocol is in bench/REPORT.md.

`expected` holds the labels the benchmark scores against. `excluded` records
every human comment that was deliberately *not* turned into a label, with the
reason -- so the exclusions can be argued with instead of being invisible.
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).parent
CASES = HERE / "raw" / "cases"
OUT = HERE / "labels"

# (file, line_start, line_end, category, severity, note, provenance)
# provenance: "human" = derived from a human inline comment on that revision,
#             "human-bot" = from an automated reviewer's comment (Copilot).
LABELS: dict[int, list[tuple]] = {
    12309: [
        ("dask/array/core.py", 5752, 5752, "bug", "high",
         "**kwargs is silently discarded instead of being forwarded to "
         "h5py.File.create_dataset", "human"),
        ("dask/array/core.py", 5813, 5813, "bug", "medium",
         "expanduser().resolve() is untested, absent from the non-VDS path, and "
         "breaks when workers and client disagree on home directories/symlinks",
         "human"),
        ("dask/array/core.py", 5704, 5704, "style", "medium",
         "new `distributed` parameter is undocumented and its name collides "
         "with dask.distributed; 'vds' was requested", "human"),
        ("dask/array/core.py", 5741, 5741, "style", "medium",
         "leftover debug `print(args)`", "human"),
        ("dask/array/core.py", 5768, 5770, "style", "low",
         "to_hdf5_distributed is badly named and its docstring does not say why "
         "one would use it (two comments, same definition)", "human"),
        ("dask/array/tests/test_array_core.py", 2491, 2491, "style", "low",
         "use the tmp_path pytest fixture instead of tmpfile", "human"),
        ("dask/array/tests/test_array_core.py", 2506, 2506, "test", "medium",
         "no test for moving the VDS and its chunks after writing, which would "
         "expose relative vs absolute paths in the VDS", "human"),
    ],
    12453: [
        # Four comments on consecutive parameters of one signature. Kept as a
        # single label because 3470 and 3473 are within the +/-3 matching
        # tolerance: two same-category labels that one finding could both
        # satisfy would make the score ambiguous.
        ("dask/array/core.py", 3470, 3477, "style", "low",
         "from_array's signature is under-annotated: chunks takes a bare `str` "
         "where Literal['auto'] is meant and untyped containers, and asarray, "
         "fancy and inline_array are `Any` instead of bool (4 comments)",
         "human"),
        ("dask/array/core.py", 3677, 3677, "style", "low",
         "`# type: ignore[unreachable]` marks a branch the annotation says "
         "cannot happen; the code path should be removed or the annotation fixed",
         "human"),
        ("dask/array/core.py", 3704, 3704, "style", "low",
         "bare `# type: ignore[assignment]` instead of declaring dsk's type",
         "human"),
        ("dask/array/rechunk.py", 272, 272, "style", "low",
         "same over-loose chunks annotation as from_array", "human"),
        ("dask/array/rechunk.py", 355, 355, "style", "low",
         "`# type: ignore[arg-type]` on len(chunks) instead of narrowing the type",
         "human"),
    ],
    12429: [
        ("dask/array/core.py", 1, 1, "style", "high",
         "`# mypy: ignore-errors` silences type checking for the whole module",
         "human"),
        ("dask/array/core.py", 3466, 3466, "style", "low",
         "chunks annotated `Any`, which adds no information", "human"),
        ("dask/array/core.py", 3673, 3673, "style", "low",
         "`# type: ignore[unreachable]` shows the annotation contradicts the "
         "docstring and the code", "human"),
        ("dask/array/rechunk.py", 273, 273, "style", "low",
         "chunks annotated `Any`, which adds no information", "human"),
    ],
    12106: [
        ("dask/array/core.py", 3889, 3889, "bug", "medium",
         "zip(..., strict=False) silently truncates when dask and zarr chunk "
         "tuples differ in length; strict=True was requested", "human"),
        ("dask/array/core.py", 3893, 3893, "bug", "medium",
         "the `nominal_dask_chunk_size % zw` branch should be unreachable if "
         "normalize_chunks honours previous_chunks, so either the branch or "
         "normalize_chunks is wrong", "human"),
        ("dask/array/tests/test_array_core.py", 5188, 5188, "test", "medium",
         "the test only triggers the warning via array.chunk-size=1; it should "
         "cover unaligned dask chunks without that setting", "human"),
    ],
    11697: [
        ("dask/array/core.py", 1732, 1732, "bug", "high",
         "__array__ starts raising for copy=False with no deprecation period",
         "human"),
        ("dask/array/core.py", 1311, 1311, "style", "medium",
         "speculative Array-API future-proofing branch should be removed until "
         "it is actually needed", "human"),
        ("dask/array/core.py", 1743, 1743, "test", "medium",
         "the np.asarray fallback path is untested", "human"),
    ],
    11769: [
        ("dask/array/blockwise.py", 273, 273, "style", "low",
         "isinstance(..., numbers.Real) guard is unnecessary; the intent is just "
         "a nan check", "human"),
    ],
    12297: [
        ("dask/_task_spec.py", 779, 779, "style", "medium",
         "the nout-mismatch error does not name the offending function, which "
         "the available dependencies would allow", "human"),
        ("dask/tests/test_delayed.py", 985, 985, "test", "low",
         "duplicate test: no meaningful difference from the preceding one",
         "human"),
    ],
    12119: [
        ("dask/array/reductions.py", 1227, 1227, "bug", "medium",
         "only np.ufunc.accumulate is special-cased; the other ufunc methods "
         "have the same missing-signature problem", "human"),
        ("dask/array/reductions.py", 1226, 1226, "style", "low",
         "the workaround has no comment linking the numpy issue it works around",
         "human"),
    ],
    11887: [
        ("dask/base.py", 1014, 1014, "bug", "medium",
         "zip() over collections and __dask_keys__() without strict=True "
         "silently truncates if the lengths disagree", "human"),
        ("dask/dataframe/dask_expr/_expr.py", 3821, 3821, "bug", "medium",
         "x() is a weakref called twice in the comprehension: the referent can "
         "be collected between the isinstance check and the value", "human-bot"),
        ("dask/dataframe/dask_expr/_expr.py", 3821, 3821, "style", "low",
         "bare `# type: ignore` with no error code", "human"),
    ],
    12185: [
        ("dask/dataframe/dask_expr/_concat.py", 69, 69, "style", "low",
         "local `import pandas as pd` duplicates the module-level import",
         "human-bot"),
    ],
    11956: [
        ("dask/dataframe/tests/test_pyarrow.py", 197, 197, "test", "medium",
         "no assertion that the dtype is still string[pyarrow] after .compute()",
         "human"),
        ("dask/dataframe/tests/test_pyarrow.py", 187, 187, "style", "low",
         "test placed in test_pyarrow.py instead of test_string_accessor.py "
         "where the other str.split tests live", "human"),
        ("dask/dataframe/dask_expr/_str_accessor.py", 193, 193, "style", "low",
         "explicit type conversions only in the expand branch, where setting "
         "dtype in both branches would do", "human"),
    ],
    12348: [
        ("dask/array/linalg.py", 1291, 1291, "perf", "low",
         "_conj_transpose conjugates unconditionally, doing needless work for "
         "real dtypes", "human"),
    ],
    12118: [
        ("dask/array/reductions.py", 1225, 1225, "bug", "medium",
         "the `dtype in func_params` test misses numpy.ufunc objects, whose "
         "accumulate always accepts dtype", "human"),
    ],
    12104: [
        ("dask/array/core.py", 3674, 3674, "bug", "medium",
         "x.shards is assigned to `chunks` rather than `previous_chunks`, unlike "
         "how .chunks is handled for zarr v2 arrays", "human"),
    ],
    12079: [
        ("dask/array/routines.py", 1575, 1575, "perf", "medium",
         "(fweights == around(fweights)).all() rounds and reduces a possibly "
         "distributed array on every call", "human"),
        ("dask/array/tests/test_routines.py", 1252, 1252, "test", "medium",
         "the test compares dask against dask instead of against numpy, so it "
         "cannot catch a shared mistake", "human"),
    ],
    11965: [
        ("dask/dataframe/dask_expr/_expr.py", 1044, 1044, "bug", "medium",
         "the prepend token is built from self.frame._name, so it is not unique "
         "to this Expr and can collide", "human"),
        ("dask/dataframe/dask_expr/_expr.py", 1095, 1095, "bug", "medium",
         "same non-unique token for the append name", "human"),
    ],
    11869: [
        ("dask/dataframe/dask_expr/_collection.py", 762, 762, "style", "low",
         "hand-rolled object-like dtype set where pandas.api.types."
         "is_object_dtype exists", "human"),
    ],
    12103: [],
    12181: [],
    12221: [],
}

# Human comments deliberately not labelled: (file, line, reason-kind, quote)
EXCLUDED: dict[int, list[tuple]] = {
    12309: [("dask/array/core.py", 5911, "enhancement",
             "asks to expose a new `compute: bool = True` parameter; a feature "
             "request, not a defect in the diff")],
    12453: [("dask/array/core.py", 3669, "not-in-diff",
             "comment anchored on a context line, so no added line can match it")],
    12429: [("dask/array/core.py", 3700, "question",
             "'What leads mypy to believe this?' asserts no defect"),
            (".gitignore", 38, "out-of-scope",
             "project policy about committing .venv/ to .gitignore, not a code "
             "defect")],
    12297: [("dask/_task_spec.py", 768, "not-in-diff",
             "anchored on a context line")],
    12119: [("dask/array/tests/test_reductions.py", 670, "question",
             "'curious why not use np.ufunc directly' is a preference, not a "
             "defect")],
    11887: [("dask/dataframe/dask_expr/_expr.py", 3814, "withdrawn",
             "the reviewer withdrew it in the same comment: 'in which case "
             "ignore this'")],
    12185: [("dask/dataframe/dask_expr/_concat.py", 86, "formatter",
             "trailing whitespace; the reviewer prompt forbids reporting what a "
             "formatter fixes"),
            ("dask/dataframe/dask_expr/_concat.py", 135, "formatter",
             "trailing whitespace"),
            ("dask/dataframe/dask_expr/_concat.py", 157, "formatter",
             "trailing whitespace")],
    11965: [("dask/dataframe/dask_expr/tests/test_map_partitions_overlap.py", 362,
             "withdrawn",
             "'Non-blocker: ... I don't have any quick suggestions'")],
    12221: [("dask/system.py", 82, "not-in-diff",
             "anchored on a context line, and the author's own out-of-scope note")],
    12104: [("dask/array/core.py", 3674, "out-of-scope",
             "asks for an equivalent change in the xarray repository")],
    12103: [("dask/utils.py", 2342, "question",
             "'I'm curious why an array having additional empty dimensions means "
             "the whole array is empty?' asserts no defect")],
    12181: [("dask/bag/core.py", 293, "value-objection",
             "'Perhaps adding a comment would be good enough' -- objects to the "
             "refactor's value, not to a defect"),
            ("dask/bag/core.py", 309, "value-objection",
             "'What are the benefits of duplicating bag in a "
             "StringMethodDispatcher class?'"),
            ("dask/bag/core.py", 1479, "value-objection",
             "'Perhaps more readable ... but is it worth a PR?'"),
            ("dask/bag/core.py", 1997, "value-objection",
             "'it looks like you have simply moved this code block around. Why?'"),
            ("dask/bag/core.py", 2554, "value-objection",
             "'Perhaps slightly more readable, but is it worth a PR?'")],
}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    total_expected = total_excluded = 0
    for number, rows in sorted(LABELS.items()):
        case = json.loads((CASES / f"{number}.json").read_text())
        expected = [
            {"file": f, "line_start": a, "line_end": b, "category": c,
             "severity": s, "note": n, "provenance": p}
            for (f, a, b, c, s, n, p) in rows
        ]
        excluded = [
            {"file": f, "line": ln, "reason_kind": k, "reason": r}
            for (f, ln, k, r) in EXCLUDED.get(number, [])
        ]
        payload = {
            "pr": number,
            "repo": case["repo"],
            "pr_url": f"https://github.com/{case['repo']}/pull/{number}",
            "title": case["title"],
            "base_sha": case["base_sha"],
            "reviewed_sha": case["reviewed_sha"],
            "reviewed_additions": case["reviewed_additions"],
            "files": [f["filename"] for f in case["files"]],
            "human_comments_on_revision": len(case["comments_on_revision"]),
            "labelled_by": "project authors",
            "protocol": "see bench/REPORT.md section 'Labelling protocol'",
            "expected": expected,
            "excluded": excluded,
        }
        (OUT / f"{number}.json").write_text(
            json.dumps(payload, indent=1, ensure_ascii=False) + "\n",
            encoding="utf-8")
        total_expected += len(expected)
        total_excluded += len(excluded)
        print(f"  {number}: {len(expected):>2} label(s), {len(excluded)} excluded "
              f"of {len(case['comments_on_revision'])} comment(s)")
    print(f"\n{len(LABELS)} cases, {total_expected} labels, "
          f"{total_excluded} documented exclusions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
