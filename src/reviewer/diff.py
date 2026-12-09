"""Analyse de diffs unifiés : hunks, découpage sous budget de tokens, diff local."""

from __future__ import annotations

import re

from .models import ChangedFile, Chunk, FileStatus, Hunk

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def estimate_tokens(text: str) -> int:
    """Estimation grossière (≈ 4 caractères par token), suffisante pour borner un budget."""
    return len(text) // 4 + 1


def parse_hunks(patch: str) -> list[Hunk]:
    """Découpe un patch (format GitHub : commence au premier ``@@``) en hunks."""
    hunks: list[Hunk] = []
    current: list[str] = []
    header = ""
    start = count = 0
    for line in patch.splitlines():
        m = HUNK_RE.match(line)
        if m:
            if current:
                hunks.append(
                    Hunk(header=header, new_start=start, new_count=count, text="\n".join(current))
                )
            header = line
            start = int(m.group(3))
            count = int(m.group(4)) if m.group(4) is not None else 1
            current = [line]
        elif current:
            current.append(line)
    if current:
        hunks.append(Hunk(header=header, new_start=start, new_count=count, text="\n".join(current)))
    return hunks


def changed_lines(patch: str) -> set[int]:
    """Numéros de lignes (nouvelle version) ajoutées ou modifiées par le patch."""
    lines: set[int] = set()
    for hunk in parse_hunks(patch):
        n = hunk.new_start
        for line in hunk.text.splitlines()[1:]:
            if line.startswith("+"):
                lines.add(n)
                n += 1
            elif line.startswith("-") or line.startswith("\\"):
                continue
            else:
                n += 1
    return lines


def _split_big_hunk(hunk: Hunk, max_tokens: int) -> list[tuple[str, tuple[int, int]]]:
    """Coupe un hunk trop gros en morceaux de lignes, en suivant la numérotation."""
    pieces: list[tuple[str, tuple[int, int]]] = []
    body = hunk.text.splitlines()[1:]
    n = hunk.new_start
    buf: list[str] = []
    first = n
    for line in body:
        if buf and estimate_tokens("\n".join([*buf, line])) > max_tokens:
            pieces.append(
                (
                    "\n".join([f"{hunk.header} (suite, à partir de la ligne {first})", *buf]),
                    (first, max(first, n - 1)),
                )
            )
            buf, first = [], n
        buf.append(line)
        if not (line.startswith("-") or line.startswith("\\")):
            n += 1
    if buf:
        pieces.append(
            (
                "\n".join([f"{hunk.header} (suite, à partir de la ligne {first})", *buf]),
                (first, max(first, n - 1)),
            )
        )
    return pieces


def split_into_chunks(filename: str, patch: str, max_tokens: int = 6000) -> list[Chunk]:
    """Regroupe les hunks consécutifs en morceaux qui tiennent dans ``max_tokens``.

    Un hunk qui dépasse seul le budget est coupé en tranches marquées ``truncated``
    (le reviewer reçoit alors un avertissement explicite, jamais un silence).
    """
    groups: list[tuple[list[str], list[tuple[int, int]], bool]] = []
    texts: list[str] = []
    ranges: list[tuple[int, int]] = []
    for hunk in parse_hunks(patch):
        rng = (hunk.new_start, hunk.new_start + max(hunk.new_count, 1) - 1)
        if estimate_tokens(hunk.text) > max_tokens:
            if texts:
                groups.append((texts, ranges, False))
                texts, ranges = [], []
            for text, piece_rng in _split_big_hunk(hunk, max_tokens):
                groups.append(([text], [piece_rng], True))
            continue
        if texts and estimate_tokens("\n".join([*texts, hunk.text])) > max_tokens:
            groups.append((texts, ranges, False))
            texts, ranges = [], []
        texts.append(hunk.text)
        ranges.append(rng)
    if texts:
        groups.append((texts, ranges, False))
    total = len(groups)
    return [
        Chunk(
            file=filename, index=i, total=total, patch="\n".join(t), line_ranges=r, truncated=trunc
        )
        for i, (t, r, trunc) in enumerate(groups)
    ]


def parse_unified_diff(text: str) -> list[ChangedFile]:
    """Lit un diff ``git diff`` local et produit des ``ChangedFile`` au format GitHub."""
    files: list[ChangedFile] = []
    blocks = re.split(r"(?m)^diff --git ", text)
    for block in blocks[1:]:
        lines = block.splitlines()
        m = re.match(r"a/(\S+) b/(\S+)", lines[0]) if lines else None
        if not m:
            continue
        old, new = m.group(1), m.group(2)
        status: FileStatus = "modified"
        patch_lines: list[str] = []
        binary = False
        in_patch = False
        for line in lines[1:]:
            if in_patch:
                patch_lines.append(line)
            elif line.startswith("new file mode"):
                status = "added"
            elif line.startswith("deleted file mode"):
                status = "removed"
            elif line.startswith("rename from"):
                status = "renamed"
            elif line.startswith("Binary files"):
                binary = True
            elif line.startswith("@@"):
                in_patch = True
                patch_lines.append(line)
        patch = "\n".join(patch_lines) if patch_lines and not binary else None
        adds = sum(1 for x in patch_lines if x.startswith("+"))
        dels = sum(1 for x in patch_lines if x.startswith("-"))
        files.append(
            ChangedFile(
                filename=new,
                status=status,
                additions=adds,
                deletions=dels,
                patch=patch,
                previous_filename=old if old != new else None,
            )
        )
    return files
