"""Pydantic v2 data model.

`Finding` is the contract between the reviewers and the judge. It is the only
place where free-form LLM output becomes typed data, so validation is strict
here and tolerant nowhere else: a reviewer that returns a malformed finding gets
one repair attempt and is then dropped with a logged warning (see `reviewer.py`).
"""

from __future__ import annotations

import hashlib
import re
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    field_validator,
    model_validator,
)

Severity = Literal["high", "medium", "low"]
Category = Literal["bug", "style", "test", "perf"]

SEVERITY_ORDER: dict[Severity, int] = {"high": 0, "medium": 1, "low": 2}
CATEGORIES: tuple[Category, ...] = ("bug", "style", "test", "perf")

# Accepted synonyms. Models reliably ignore an enum constraint in a prompt, and
# rejecting "critical" or "performance" outright would throw away a valid finding
# over vocabulary.
_SEVERITY_ALIASES: dict[str, Severity] = {
    "critical": "high", "blocker": "high", "major": "high", "error": "high",
    "warning": "medium", "moderate": "medium", "medium-high": "medium",
    "minor": "low", "nit": "low", "info": "low", "suggestion": "low",
}
_CATEGORY_ALIASES: dict[str, Category] = {
    "bugs": "bug", "defect": "bug", "correctness": "bug", "logic": "bug",
    "security": "bug", "crash": "bug",
    "tests": "test", "testing": "test", "missing_test": "test",
    "missing-tests": "test", "coverage": "test",
    "performance": "perf", "efficiency": "perf", "optimization": "perf",
    "readability": "style", "lint": "style", "naming": "style",
    "maintainability": "style", "docs": "style", "documentation": "style",
}


class Finding(BaseModel):
    """One review remark, as returned by a reviewer and re-scored by the judge."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    file: str
    line_start: int | None = None
    line_end: int | None = None
    severity: Severity
    category: Category
    title: str = Field(min_length=1, max_length=200)
    justification: str = Field(min_length=1)
    suggestion: str | None = None
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]

    # Provenance. Not part of the brief's schema, but the judge needs to know
    # which reviewer produced what in order to treat agreement as evidence, and
    # the benchmark needs it to attribute errors.
    reviewer: str = ""
    agreed_by: tuple[str, ...] = ()

    @field_validator("severity", mode="before")
    @classmethod
    def _normalise_severity(cls, value: object) -> object:
        if isinstance(value, str):
            key = value.strip().lower()
            return _SEVERITY_ALIASES.get(key, key)
        return value

    @field_validator("category", mode="before")
    @classmethod
    def _normalise_category(cls, value: object) -> object:
        if isinstance(value, str):
            key = value.strip().lower().replace(" ", "_")
            return _CATEGORY_ALIASES.get(key, key)
        return value

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp_confidence(cls, value: object) -> object:
        """Coerce to [0, 1] instead of rejecting the finding.

        Models do two different things wrong here, and the fix differs:
          * answer on a 0-100 scale (85 means 0.85), and
          * overshoot a 0-1 scale slightly (1.5 means "very confident").

        A value above 10 is read as a percentage; between 1 and 10 it is read as
        an overshoot and clamped. The boundary is a judgement call -- a genuine
        0-10 scale would be misread -- so it is documented rather than hidden,
        and the prompt asks explicitly for 0..1.
        """
        if isinstance(value, bool):
            # Pydantic's lax mode would turn True into 1.0, i.e. maximum
            # confidence from a meaningless answer -- which would then survive
            # every downstream filter. Rejecting the finding is safer.
            raise ValueError("confidence must be a number in [0, 1], not a boolean")
        if isinstance(value, (int, float)):
            number = float(value)
            if number > 100.0:
                return 1.0
            if number > 10.0:
                return number / 100.0
            return min(1.0, max(0.0, number))
        return value

    @field_validator("title", mode="before")
    @classmethod
    def _one_line_title(cls, value: object) -> object:
        """The brief requires a one-line title; collapse whatever arrives."""
        if isinstance(value, str):
            collapsed = re.sub(r"\s+", " ", value).strip().lstrip("#").strip()
            return collapsed[:200]
        return value

    @field_validator("suggestion", "justification", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("line_start", "line_end", mode="before")
    @classmethod
    def _coerce_line(cls, value: object) -> object:
        """Accept "12", 12.0, "" and null; reject anything else downstream."""
        if value is None or value == "":
            return None
        if isinstance(value, str):
            digits = re.search(r"\d+", value)
            return int(digits.group()) if digits else None
        if isinstance(value, float):
            return int(value)
        return value

    @model_validator(mode="after")
    def _check_line_range(self) -> Self:
        """Repair an inverted or half-specified range rather than failing.

        A reviewer that reports line_end < line_start has mixed up its bounds,
        not hallucinated a defect; the finding is still worth publishing.
        """
        if self.line_start is not None and self.line_start < 1:
            raise ValueError("line_start must be >= 1 when provided")
        if self.line_end is not None and self.line_end < 1:
            raise ValueError("line_end must be >= 1 when provided")
        if self.line_start is None and self.line_end is not None:
            object.__setattr__(self, "line_start", self.line_end)
        if self.line_end is None and self.line_start is not None:
            object.__setattr__(self, "line_end", self.line_start)
        if (self.line_start is not None and self.line_end is not None
                and self.line_end < self.line_start):
            # Swap through locals: assigning line_start first would clobber the
            # value line_end needs to read.
            lower, upper = self.line_end, self.line_start
            object.__setattr__(self, "line_start", lower)
            object.__setattr__(self, "line_end", upper)
        return self

    @property
    def severity_rank(self) -> int:
        return SEVERITY_ORDER[self.severity]

    @property
    def line_span(self) -> tuple[int, int] | None:
        if self.line_start is None or self.line_end is None:
            return None
        return (self.line_start, self.line_end)

    def overlaps(self, other: Finding, tolerance: int = 3) -> bool:
        """Do two findings point at the same place? Used by the judge and the benchmark.

        Findings without line numbers fall back to same-file comparison, because
        a file-level remark and a line-level one about the same thing should still
        be comparable.
        """
        if self.file != other.file:
            return False
        a, b = self.line_span, other.line_span
        if a is None or b is None:
            return True
        return a[0] - tolerance <= b[1] and b[0] - tolerance <= a[1]

    def sort_key(self) -> tuple[int, float, str, int]:
        """Severity first, then confidence, as the brief requires."""
        return (self.severity_rank, -self.confidence, self.file,
                self.line_start if self.line_start is not None else 0)

    def fingerprint(self) -> str:
        return hashlib.sha256(
            f"{self.file}|{self.line_start}|{self.category}|{self.title.lower()}".encode()
        ).hexdigest()[:12]


class Hunk(BaseModel):
    """One `@@` block of a unified diff, with absolute new-file line numbers."""

    model_config = ConfigDict(frozen=True)

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[str, ...]

    @property
    def new_end(self) -> int:
        return self.new_start + max(0, self.new_count - 1)

    @property
    def header(self) -> str:
        return f"@@ -{self.old_start},{self.old_count} +{self.new_start},{self.new_count} @@"

    def added_lines(self) -> list[tuple[int, str]]:
        """(new-file line number, text) for every added line."""
        out: list[tuple[int, str]] = []
        lineno = self.new_start
        for raw in self.lines:
            if raw.startswith("+"):
                out.append((lineno, raw[1:]))
                lineno += 1
            elif not raw.startswith("-"):
                lineno += 1
        return out

    def to_text(self, *, numbered: bool = True) -> str:
        """Render for the prompt.

        Line numbers are prefixed because a model that only sees `+`/`-` markers
        cannot know where a hunk lands and will invent line numbers. Added lines
        are marked so the reviewer can honour "review only the changed lines".
        """
        if not numbered:
            return "\n".join([self.header, *self.lines])
        out = [self.header]
        lineno = self.new_start
        for raw in self.lines:
            if raw.startswith("+"):
                out.append(f"{lineno:>6} + {raw[1:]}")
                lineno += 1
            elif raw.startswith("-"):
                out.append(f"{'':>6} - {raw[1:]}")
            else:
                out.append(f"{lineno:>6}   {raw[1:] if raw.startswith(' ') else raw}")
                lineno += 1
        return "\n".join(out)


class ChangedFile(BaseModel):
    """One entry of `GET /repos/{owner}/{repo}/pulls/{n}/files`."""

    model_config = ConfigDict(frozen=True)

    filename: str
    status: Literal["added", "removed", "modified", "renamed", "copied",
                    "changed", "unchanged"] = "modified"
    additions: NonNegativeInt = 0
    deletions: NonNegativeInt = 0
    changes: NonNegativeInt = 0
    patch: str | None = None
    sha: str | None = None
    previous_filename: str | None = None
    hunks: tuple[Hunk, ...] = ()

    @property
    def is_test_file(self) -> bool:
        base = self.filename.rsplit("/", 1)[-1]
        return (base.startswith("test_") or base.endswith(("_test.py", "_test.go"))
                or "/tests/" in f"/{self.filename}" or "/test/" in f"/{self.filename}")

    @property
    def language(self) -> str:
        ext = self.filename.rsplit(".", 1)[-1].lower() if "." in self.filename else ""
        return {
            "py": "python", "pyi": "python", "pyx": "cython",
            "js": "javascript", "jsx": "javascript", "mjs": "javascript",
            "ts": "typescript", "tsx": "typescript",
            "go": "go", "rs": "rust", "rb": "ruby", "java": "java",
            "c": "c", "h": "c", "cc": "cpp", "cpp": "cpp", "hpp": "cpp",
            "sh": "shell", "bash": "shell", "sql": "sql",
            "md": "markdown", "rst": "rst", "yml": "yaml", "yaml": "yaml",
            "json": "json", "toml": "toml", "cfg": "ini", "ini": "ini",
        }.get(ext, ext or "text")

    @property
    def added_line_numbers(self) -> frozenset[int]:
        """The lines a reviewer is allowed to comment on."""
        return frozenset(ln for h in self.hunks for ln, _ in h.added_lines())


class Chunk(BaseModel):
    """A unit of review work: one file, or part of a file when the patch is large.

    `index`/`total` are carried so a reviewer prompt can say "part 2 of 3" -- a
    model that does not know it is seeing a fragment tends to complain about
    missing context that is simply in another chunk.
    """

    model_config = ConfigDict(frozen=True)

    file: ChangedFile
    hunks: tuple[Hunk, ...]
    index: int = 0
    total: int = 1
    est_tokens: NonNegativeInt = 0

    @property
    def chunk_id(self) -> str:
        return f"{self.file.filename}#{self.index + 1}/{self.total}"

    @property
    def is_split(self) -> bool:
        return self.total > 1

    @property
    def added_line_numbers(self) -> frozenset[int]:
        return frozenset(ln for h in self.hunks for ln, _ in h.added_lines())

    def to_prompt_text(self) -> str:
        head = (f"File: {self.file.filename}\n"
                f"Status: {self.file.status} (+{self.file.additions}/-{self.file.deletions})\n"
                f"Language: {self.file.language}")
        if self.is_split:
            head += f"\nChunk: {self.index + 1} of {self.total} for this file"
        body = "\n".join(h.to_text() for h in self.hunks)
        return f"{head}\n\nDiff (line numbers are those of the new file):\n{body}"


class PRRef(BaseModel):
    """A pull request, parsed from a URL or `owner/repo#n`."""

    model_config = ConfigDict(frozen=True)

    owner: str
    repo: str
    number: int = Field(gt=0)

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"

    @property
    def api_path(self) -> str:
        return f"/repos/{self.owner}/{self.repo}/pulls/{self.number}"


class PullRequest(BaseModel):
    """PR metadata the orchestrator uses to decide what deserves attention."""

    ref: PRRef
    title: str = ""
    body: str = ""
    head_sha: str = ""
    base_sha: str = ""
    author: str = ""
    files: tuple[ChangedFile, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()  # (filename, reason)

    @property
    def touches_tests(self) -> bool:
        """Whether the PR changes any test file at all.

        The reviewer rule "flag missing tests when logic changes and no test file
        changes" needs this at PR level: a single file cannot tell.
        """
        return any(f.is_test_file for f in self.files)

    @property
    def total_additions(self) -> int:
        return sum(f.additions for f in self.files)


class ReviewStats(BaseModel):
    """Counts for the review card and the benchmark."""

    files_total: int = 0
    files_reviewed: int = 0
    files_skipped: int = 0
    chunks: int = 0
    raw_findings: int = 0
    after_merge: int = 0
    published: int = 0
    dropped_low_confidence: int = 0
    merged_groups: int = 0
    reviewer_failures: int = 0
    invalid_json_repaired: int = 0
    invalid_json_dropped: int = 0
    by_category: dict[str, int] = Field(default_factory=dict)
    by_severity: dict[str, int] = Field(default_factory=dict)
    llm_calls: int = 0
    cache_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class Timings(BaseModel):
    """Wall-clock breakdown; `concurrency` and `peak_overlap` back the speedup table."""

    fetch_s: NonNegativeFloat = 0.0
    orchestrate_s: NonNegativeFloat = 0.0
    review_s: NonNegativeFloat = 0.0
    judge_s: NonNegativeFloat = 0.0
    total_s: NonNegativeFloat = 0.0
    concurrency: int = 1
    peak_overlap: int = 0
    sum_reviewer_s: NonNegativeFloat = 0.0

    @property
    def parallel_gain(self) -> float:
        """Summed reviewer time over review wall clock: ~1.0 means no overlap."""
        return self.sum_reviewer_s / self.review_s if self.review_s else 0.0


class ReviewReport(BaseModel):
    """The final artefact: `review.json` is this model, dumped."""

    pr_url: str
    findings: list[Finding] = Field(default_factory=list)
    stats: ReviewStats = Field(default_factory=ReviewStats)
    timings: Timings = Field(default_factory=Timings)
    model: str = ""
    min_confidence: float = 0.6
    generated_at: str = ""

    def sorted_findings(self) -> list[Finding]:
        return sorted(self.findings, key=lambda f: f.sort_key())

    def by_category(self) -> dict[str, list[Finding]]:
        """Grouped for the review card, in the brief's category order."""
        groups: dict[str, list[Finding]] = {c: [] for c in CATEGORIES}
        for finding in self.sorted_findings():
            groups[finding.category].append(finding)
        return {k: v for k, v in groups.items() if v}

    @property
    def has_high_severity(self) -> bool:
        return any(f.severity == "high" for f in self.findings)
