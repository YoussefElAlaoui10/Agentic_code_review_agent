#!/usr/bin/env python3
"""Print a cached case for labelling: the reviewed diff plus its human comments."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

RAW = Path(__file__).parent / "raw" / "cases"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def added_lines(patch: str | None) -> dict[int, str]:
    out: dict[int, str] = {}
    if not patch:
        return out
    lineno = 0
    for raw in patch.splitlines():
        m = _HUNK.match(raw)
        if m:
            lineno = int(m.group(1))
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            out[lineno] = raw[1:]
            lineno += 1
        elif raw.startswith(("-", "\\")):
            continue
        else:
            lineno += 1
    return out


def show(number: int, body_chars: int = 330) -> None:
    case = json.loads((RAW / f"{number}.json").read_text())
    print(f"\n{'=' * 76}\nPR #{number}  {case['title'][:66]}")
    print(f"  rev {case['reviewed_sha'][:8]}  +{case['reviewed_additions']}  "
          f"{', '.join(f['filename'] for f in case['files'])[:110]}")
    adds = {f["filename"]: added_lines(f.get("patch")) for f in case["files"]}
    for c in case["comments_on_revision"]:
        line = c.get("original_line")
        src = adds.get(c["path"], {})
        present = line in src if line else False
        print(f"\n  --- {c['path']}:{line}  [{'in diff' if present else 'NOT IN DIFF'}]")
        if line:
            for ln in range(line - 1, line + 2):
                if ln in src:
                    mark = ">>" if ln == line else "  "
                    print(f"      {mark}{ln:>5} + {src[ln][:84]}")
        print(f"      C: {' '.join(c['body'].split())[:body_chars]}")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        show(int(arg))
