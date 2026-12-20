"""Modèles de données (Pydantic v2) partagés par toute la chaîne de revue."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Severity = Literal["high", "medium", "low"]
Category = Literal["bug", "style", "test", "perf"]
FileStatus = Literal["added", "removed", "modified", "renamed", "copied", "changed", "unchanged"]

SEVERITY_RANK: dict[str, int] = {"high": 0, "medium": 1, "low": 2}


class Finding(BaseModel):
    """Un constat de revue. Contrat de sortie : les clés restent en anglais."""

    file: str
    line_start: int | None = None
    line_end: int | None = None
    severity: Severity
    category: Category
    title: str = Field(min_length=1)
    justification: str = Field(min_length=1)
    suggestion: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("title")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return " ".join(v.split())

    @model_validator(mode="after")
    def _ordered_lines(self) -> Finding:
        if self.line_start is not None and self.line_end is None:
            self.line_end = self.line_start
        if (
            self.line_start is not None
            and self.line_end is not None
            and self.line_end < self.line_start
        ):
            self.line_start, self.line_end = self.line_end, self.line_start
        return self


class ReviewerOutput(BaseModel):
    """Réponse brute attendue d'un reviewer : des appels d'outils ou des constats."""

    tool_calls: list[ToolCall] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)


class ToolCall(BaseModel):
    name: str
    path: str | None = None
    query: str | None = None
    symbol: str | None = None
    start_line: int | None = None
    end_line: int | None = None


class Hunk(BaseModel):
    """Un hunk de diff unifié, avec ses bornes dans la nouvelle version du fichier."""

    header: str
    new_start: int
    new_count: int
    text: str


class ChangedFile(BaseModel):
    """Un fichier modifié par la PR (sous-ensemble de GET /pulls/{n}/files)."""

    filename: str
    status: FileStatus = "modified"
    additions: int = 0
    deletions: int = 0
    patch: str | None = None
    previous_filename: str | None = None


class SkippedFile(BaseModel):
    filename: str
    reason: str


class PRInfo(BaseModel):
    owner: str
    repo: str
    number: int
    title: str = ""
    body: str = ""
    head_sha: str = ""
    url: str = ""


class Chunk(BaseModel):
    """Morceau de patch à revoir, sous le budget de tokens."""

    file: str
    index: int
    total: int
    patch: str
    line_ranges: list[tuple[int, int]] = Field(default_factory=list)
    truncated: bool = False


class ReviewTask(BaseModel):
    """Tâche confiée à un reviewer par l'orchestrateur."""

    chunk: Chunk
    file_status: str = "modified"
    full_file: str | None = None
    test_file: str | None = None
    test_file_content: str | None = None
    notes: list[str] = Field(default_factory=list)


class DroppedFinding(BaseModel):
    finding: Finding
    reason: str


class TaskTiming(BaseModel):
    task: str
    start_s: float
    end_s: float
    ok: bool
    error: str | None = None


class Stats(BaseModel):
    files_changed: int = 0
    files_skipped: int = 0
    tasks: int = 0
    tasks_failed: int = 0
    raw_findings: int = 0
    final_findings: int = 0
    dropped: int = 0
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class Timings(BaseModel):
    fetch_s: float = 0.0
    review_s: float = 0.0
    judge_s: float = 0.0
    total_s: float = 0.0
    concurrency: int = 3
    sum_task_s: float = 0.0
    tasks: list[TaskTiming] = Field(default_factory=list)


class ReviewReport(BaseModel):
    pr_url: str
    title: str = ""
    model: str = ""
    judge_model: str = ""
    prompt_version: str = ""
    min_confidence: float = 0.6
    findings: list[Finding] = Field(default_factory=list)
    dropped: list[DroppedFinding] = Field(default_factory=list)
    skipped_files: list[SkippedFile] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    stats: Stats = Field(default_factory=Stats)
    timings: Timings = Field(default_factory=Timings)


def sort_findings(findings: list[Finding]) -> list[Finding]:
    """Tri final : sévérité, puis confiance décroissante, puis position."""
    return sorted(
        findings,
        key=lambda f: (SEVERITY_RANK[f.severity], -f.confidence, f.file, f.line_start or 0),
    )


ReviewerOutput.model_rebuild()


# Schémas JSON de sortie, écrits à la main (sans $ref) pour que les petits modèles locaux
# puissent être contraints dessus par Ollama.
_SEVERITIES = ["high", "medium", "low"]
_CATEGORIES = ["bug", "style", "test", "perf"]
BUILTIN_TOOL_NAMES = ("read_file", "search_repo")


def reviewer_output_schema(tool_names: tuple[str, ...] = BUILTIN_TOOL_NAMES) -> dict[str, object]:
    """Schéma de sortie du reviewer ; les outils MCP ajoutent leurs noms et paramètres."""
    call_props: dict[str, object] = {
        "name": {"type": "string", "enum": list(tool_names)},
        "path": {"type": ["string", "null"]},
        "query": {"type": ["string", "null"]},
    }
    if tool_names != BUILTIN_TOOL_NAMES:
        call_props |= {
            "symbol": {"type": ["string", "null"]},
            "start_line": {"type": ["integer", "null"]},
            "end_line": {"type": ["integer", "null"]},
        }
    schema = dict(_REVIEWER_SCHEMA_BASE)
    schema["properties"] = {
        "tool_calls": {
            "type": "array",
            "items": {"type": "object", "properties": call_props, "required": ["name"]},
        },
        **_REVIEWER_SCHEMA_BASE["properties"],  # type: ignore[dict-item]
    }
    return schema


_REVIEWER_SCHEMA_BASE: dict[str, object] = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line_start": {"type": "integer"},
                    "line_end": {"type": ["integer", "null"]},
                    "severity": {"type": "string", "enum": _SEVERITIES},
                    "category": {"type": "string", "enum": _CATEGORIES},
                    "title": {"type": "string"},
                    "justification": {"type": "string"},
                    "suggestion": {"type": ["string", "null"]},
                    "confidence": {"type": "number"},
                },
                "required": [
                    "file",
                    "line_start",
                    "severity",
                    "category",
                    "title",
                    "justification",
                    "confidence",
                ],
            },
        },
    },
    "required": ["tool_calls", "findings"],
}
REVIEWER_OUTPUT_SCHEMA = reviewer_output_schema()
JUDGE_OUTPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    # La raison d'abord : le modèle argumente avant de trancher.
                    "id": {"type": "integer"},
                    "reason": {"type": "string"},
                    "keep": {"type": "boolean"},
                    "confidence": {"type": "number"},
                    "severity": {"type": "string", "enum": _SEVERITIES},
                },
                "required": ["id", "reason", "keep", "confidence", "severity"],
            },
        }
    },
    "required": ["verdicts"],
}
