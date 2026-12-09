#!/usr/bin/env python3
"""Fetch benchmark cases at the revision the human reviewer actually saw.

Why not the merged diff: review comments are written against an earlier push,
and in a healthy project most of them are addressed before merge. Labelling the
merged diff from those comments would produce ground truth that the defect no
longer satisfies -- unreachable recall by construction.

So each case is a (pull request, reviewed revision) pair:

  * `original_commit_id` on a review comment is the SHA the comment was made on;
  * `compare/{base}...{that SHA}` returns that revision's diff, with patches;
  * only comments written on that same revision are kept, so every comment and
    the diff describe the same code.

Everything lands in bench/raw/cases/, so labelling and scoring never re-hit the
API.

    GITHUB_TOKEN=... python bench/fetch_cases.py 12309 12103 ...
"""

from __future__ import annotations

import collections
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

RAW = Path(__file__).parent / "raw" / "cases"
REPO = "dask/dask"
COMMENT_FIELDS = (
    "id", "path", "line", "start_line", "original_line", "original_start_line",
    "side", "body", "in_reply_to_id", "html_url", "commit_id",
    "original_commit_id", "diff_hunk",
)


def gh(path: str) -> Any:
    out = subprocess.run(["gh", "api", path], capture_output=True, text=True,
                         check=True)
    return json.loads(out.stdout)


def pick_revision(comments: list[dict]) -> str | None:
    """The revision with the most top-level comments.

    A PR reviewed across several pushes yields several revisions; taking the
    most-commented one keeps the largest consistent (diff, comments) pair rather
    than mixing revisions, which would place comments on lines that revision
    does not contain.
    """
    counter = collections.Counter(
        c["original_commit_id"] for c in comments
        if not c.get("in_reply_to_id") and c.get("original_commit_id")
    )
    return counter.most_common(1)[0][0] if counter else None


def fetch(number: int) -> dict | None:
    meta = gh(f"repos/{REPO}/pulls/{number}")
    raw_comments = gh(f"repos/{REPO}/pulls/{number}/comments?per_page=100")
    comments = [{k: c.get(k) for k in COMMENT_FIELDS} for c in raw_comments]

    revision = pick_revision(comments)
    if revision is None:
        print(f"  {number}: no inline comment with a revision; skipped")
        return None

    base = (meta.get("base") or {}).get("sha", "")
    compare = gh(f"repos/{REPO}/compare/{base}...{revision}")
    files = [
        {k: f.get(k) for k in ("filename", "status", "additions", "deletions", "patch")}
        for f in compare.get("files", [])
    ]
    on_revision = [
        c for c in comments
        if c.get("original_commit_id") == revision and not c.get("in_reply_to_id")
    ]
    return {
        "number": number,
        "repo": REPO,
        "title": meta.get("title", ""),
        "body": (meta.get("body") or "")[:3000],
        "base_sha": base,
        "reviewed_sha": revision,
        "merged_sha": (meta.get("merge_commit_sha") or ""),
        "merged_additions": meta.get("additions", 0),
        "reviewed_additions": sum(f["additions"] or 0 for f in files),
        "files": files,
        "comments_on_revision": on_revision,
        "comments_other_revisions": [
            c for c in comments
            if c.get("original_commit_id") != revision and not c.get("in_reply_to_id")
        ],
        "replies": [c for c in comments if c.get("in_reply_to_id")],
    }


def main(numbers: list[int]) -> int:
    RAW.mkdir(parents=True, exist_ok=True)
    for number in numbers:
        target = RAW / f"{number}.json"
        case = fetch(number)
        if case is None:
            continue
        target.write_text(json.dumps(case, indent=1), encoding="utf-8")
        print(f"  {number}: rev {case['reviewed_sha'][:8]}, "
              f"{len(case['files'])} file(s), +{case['reviewed_additions']}, "
              f"{len(case['comments_on_revision'])} comment(s) on that revision "
              f"({len(case['comments_other_revisions'])} on others)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main([int(a) for a in sys.argv[1:]]))
