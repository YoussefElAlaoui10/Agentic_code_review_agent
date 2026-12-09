"""Modèles de données (Pydantic v2) partagés par toute la chaîne de revue."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Severity = Literal["high", "medium", "low"]
Category = Literal["bug", "style", "test", "perf"]
FileStatus = Literal["added", "removed", "modified", "renamed", "copied", "changed", "unchanged"]

SEVERITY_RANK: dict[str, int] = {"high": 0, "medium": 1, "low": 2}


class Finding(BaseModel):
    """Un constat émis par un reviewer (contrat de sortie du LLM)."""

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
    def _one_line(cls, value: str) -> str:
        return " ".join(value.split())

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


class PullRequestRef(BaseModel):
    """Identifiant d'une PR extrait de son URL."""

    owner: str
    repo: str
    number: int

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


class PullRequestInfo(BaseModel):
    """Métadonnées de la PR utiles à l'orchestrateur."""

    ref: PullRequestRef
    title: str
    body: str = ""
    head_sha: str
    base_sha: str


class ChangedFile(BaseModel):
    """Un fichier modifié par la PR, tel que renvoyé par `/pulls/{n}/files`."""

    filename: str
    status: FileStatus
    additions: int
    deletions: int
    patch: str | None = None
    previous_filename: str | None = None


class SkippedFile(BaseModel):
    """Fichier écarté avant revue, avec le motif."""

    filename: str
    reason: str


class Chunk(BaseModel):
    """Morceau de patch soumis à un reviewer (un ou plusieurs hunks)."""

    file: str
    index: int
    total: int
    patch: str
    line_start: int | None = None
    line_end: int | None = None
    partial: bool = False
    """Vrai si un hunk a dû être tronqué pour tenir dans le budget de tokens."""

    @property
    def key(self) -> str:
        return f"{self.file}#{self.index + 1}/{self.total}"


class RelatedFile(BaseModel):
    """Fichier joint comme contexte (fichier complet, test associé…)."""

    path: str
    content: str
    role: str = "contexte"


class ChunkReview(BaseModel):
    """Résultat d'un reviewer sur un morceau. Ne lève jamais : l'erreur est consignée."""

    chunk_key: str
    file: str
    findings: list[Finding] = Field(default_factory=list)
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)
    repaired: bool = False
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    duration_s: float = 0.0
    started_s: float = 0.0
    """Début et fin relatifs au lancement des reviewers (pour la frise temporelle)."""
    ended_s: float = 0.0


class ReviewTask(BaseModel):
    """Tâche décidée par l'orchestrateur : un morceau et le contexte à joindre."""

    chunk: Chunk
    file_status: str = "modified"
    related: list[RelatedFile] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    """Remarques de l'orchestrateur transmises au reviewer (ex. tests modifiés par la PR)."""


class ReviewStats(BaseModel):
    files_total: int = 0
    files_skipped: int = 0
    chunks_total: int = 0
    chunks_reviewed: int = 0
    chunks_failed: int = 0
    findings_raw: int = 0
    findings_final: int = 0
    findings_dropped: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class Timings(BaseModel):
    """Durées en secondes (horloge murale)."""

    fetch_s: float = 0.0
    plan_s: float = 0.0
    review_s: float = 0.0
    """Durée murale de la phase parallèle des reviewers."""
    review_sum_s: float = 0.0
    """Somme des durées individuelles : ce qu'aurait pris une exécution séquentielle."""
    concurrency: int = 1
    judge_s: float = 0.0
    total_s: float = 0.0
    per_chunk_s: dict[str, float] = Field(default_factory=dict)


class DroppedFinding(BaseModel):
    """Constat écarté par le juge, avec le motif (traçabilité)."""

    finding: Finding
    reason: str


class ReviewReport(BaseModel):
    """Sortie finale de la revue."""

    pr_url: str
    findings: list[Finding] = Field(default_factory=list)
    dropped: list[DroppedFinding] = Field(default_factory=list)
    skipped_files: list[SkippedFile] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    stats: ReviewStats = Field(default_factory=ReviewStats)
    timings: Timings = Field(default_factory=Timings)
    model: str | None = None
    prompt_version: str | None = None
    chunk_reviews: list[ChunkReview] = Field(default_factory=list)
    """Détail par morceau (durées, tokens, erreurs) pour l'analyse et le benchmark."""
