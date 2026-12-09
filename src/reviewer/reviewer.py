"""The reviewer: one LLM call per chunk, returning validated findings.

Three layers of defence between a model's answer and a published finding:

1. `extract_json` recovers the JSON object from whatever wrapper the model put
   around it (code fence, preamble, trailing commentary).
2. If that fails, one **repair retry** quotes the broken answer back and asks for
   JSON only. After that the chunk is dropped with a logged warning -- the brief
   allows exactly one repair, and a second would double the cost of the worst
   case for little gain.
3. Each finding is validated by Pydantic, then checked against the diff: a
   finding whose cited line the chunk never touched is discarded. This is the
   single largest source of false positives, because a model that is shown only
   `+`/`-` markers will invent line numbers.

A failure anywhere here is contained in the returned `ReviewTask`: one bad file
must never abort the run.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from .llm import LLMClient, LLMError
from .models import Chunk, Finding

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
LINE_SNAP_TOLERANCE = 3

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)

_REPAIR_INSTRUCTION = (
    "Your previous answer was not valid JSON and could not be parsed.\n\n"
    "Reply again with the JSON object only: no prose before or after it, no "
    "markdown code fence, no explanation. The shape is:\n"
    '{"findings": [...]}\n\n'
    'If you have nothing to report, reply exactly {"findings": []}.'
)


class PromptNotFoundError(RuntimeError):
    """A prompt file is missing. Prompts are data, not code, and must exist."""


def load_prompt(name: str, *, directory: Path | None = None) -> str:
    """Read a prompt from `prompts/`. Kept out of the source per the brief."""
    base = directory or PROMPTS_DIR
    path = base / f"{name}.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise PromptNotFoundError(
            f"prompt {name!r} not found at {path}. The prompts/ directory ships "
            "with the package and must not be deleted."
        ) from exc


@dataclass(slots=True)
class ReviewTask:
    """The outcome of reviewing one chunk, including its own diagnostics."""

    chunk_id: str
    file: str
    findings: list[Finding] = field(default_factory=list)
    attempts: int = 0
    repaired: bool = False
    dropped_invalid_json: bool = False
    rejected_findings: int = 0
    latency_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    from_cache: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def extract_json(text: str) -> dict | list | None:
    """Recover a JSON payload from a model answer, or None if there is none.

    Returning None means "ask for a repair"; an empty findings list is a valid
    answer and must not be confused with a parse failure.
    """
    if text is None:
        return None
    stripped = text.strip()
    if not stripped:
        return None

    candidates: list[str] = []
    fenced = _FENCE_RE.search(stripped)
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(stripped)
    # Widest brace/bracket span, for answers wrapped in prose.
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = stripped.find(opener), stripped.rfind(closer)
        if 0 <= start < end:
            candidates.append(stripped[start:end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, (dict, list)):
            return parsed
    return None


def findings_from_payload(payload: dict | list) -> list[dict] | None:
    """Pull the list of raw findings out of an accepted payload."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    for key in ("findings", "issues", "comments", "results", "review"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    if not payload:
        return []  # `{}` means nothing to report
    if {"severity", "category"} & set(payload):
        return [payload]  # a single bare finding
    return None


class Reviewer:
    """Reviews one chunk at a time. Stateless apart from its client and prompt."""

    def __init__(
        self,
        client: LLMClient,
        *,
        prompt_name: str = "reviewer",
        prompts_dir: Path | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2000,
        role: str = "reviewer",
    ) -> None:
        self.client = client
        self.system_prompt = load_prompt(prompt_name, directory=prompts_dir)
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.role = role

    def build_user_message(self, chunk: Chunk, *, pr_touches_tests: bool = True,
                           extra_context: str = "") -> str:
        """Compose the per-chunk prompt.

        `pr_touches_tests` is passed in rather than inferred: the missing-test
        rule is a property of the whole pull request, and a single chunk cannot
        see whether some other file added a test.
        """
        parts = [chunk.to_prompt_text()]
        if not pr_touches_tests:
            parts.append(
                "Note: this pull request changes no test file at all, so the "
                "missing-test rule applies if this diff changes logic."
            )
        else:
            parts.append(
                "Note: this pull request does change test files elsewhere. Only "
                "report a missing test if the specific symbol changed here is "
                "left unverified."
            )
        if extra_context:
            parts.append(f"Additional context:\n{extra_context}")
        parts.append("Review this diff now and reply with JSON only.")
        return "\n\n".join(parts)

    async def review(
        self,
        chunk: Chunk,
        *,
        pr_touches_tests: bool = True,
        extra_context: str = "",
    ) -> ReviewTask:
        """Review one chunk. Never raises; failures land in `ReviewTask.error`."""
        started = time.perf_counter()
        task = ReviewTask(chunk_id=chunk.chunk_id, file=chunk.file.filename)
        user_message = self.build_user_message(
            chunk, pr_touches_tests=pr_touches_tests, extra_context=extra_context)
        messages = [{"role": "user", "content": user_message}]

        try:
            response = await self.client.complete(
                messages, system=self.system_prompt,
                temperature=self.temperature, max_tokens=self.max_tokens)
            task.attempts = 1
            task.prompt_tokens += response.prompt_tokens
            task.completion_tokens += response.completion_tokens
            task.from_cache = response.from_cache
            payload = extract_json(response.text)
            raw_findings = findings_from_payload(payload) if payload is not None else None

            if raw_findings is None:
                # One repair attempt, quoting the unusable answer back.
                logger.warning("%s: unparseable answer, asking for a repair",
                               chunk.chunk_id)
                repair_messages = [
                    *messages,
                    {"role": "assistant", "content": response.text[:4000]},
                    {"role": "user", "content": _REPAIR_INSTRUCTION},
                ]
                repaired = await self.client.complete(
                    repair_messages, system=self.system_prompt,
                    temperature=self.temperature, max_tokens=self.max_tokens)
                task.attempts = 2
                task.repaired = True
                task.prompt_tokens += repaired.prompt_tokens
                task.completion_tokens += repaired.completion_tokens
                payload = extract_json(repaired.text)
                raw_findings = findings_from_payload(payload) if payload is not None else None

            if raw_findings is None:
                task.dropped_invalid_json = True
                task.error = "model did not return valid JSON after one repair attempt"
                logger.warning("%s: %s", chunk.chunk_id, task.error)
                return task

            task.findings = self._validate(raw_findings, chunk, task)

        except LLMError as exc:
            task.error = str(exc)
            logger.warning("%s: %s", chunk.chunk_id, task.error)
        except Exception as exc:  # defensive: one chunk must not sink the run
            task.error = f"{type(exc).__name__}: {exc}"
            logger.exception("%s: unexpected reviewer failure", chunk.chunk_id)
        finally:
            task.latency_s = time.perf_counter() - started
        return task

    def _validate(self, raw_findings: list[dict], chunk: Chunk,
                  task: ReviewTask) -> list[Finding]:
        """Coerce, then drop what the diff cannot support."""
        touched = chunk.added_line_numbers
        accepted: list[Finding] = []

        for raw in raw_findings:
            payload = dict(raw)
            payload.setdefault("file", chunk.file.filename)
            payload["reviewer"] = self.role
            try:
                finding = Finding.model_validate(payload)
            except ValidationError as exc:
                task.rejected_findings += 1
                logger.debug("%s: rejected a malformed finding (%s)",
                             chunk.chunk_id, exc.error_count())
                continue

            # A reviewer may only talk about the file it was given.
            if finding.file != chunk.file.filename:
                finding = finding.model_copy(update={"file": chunk.file.filename})

            snapped = self._snap_to_touched_line(finding, touched)
            if snapped is None:
                task.rejected_findings += 1
                logger.debug("%s: dropped finding at line %s, outside the diff",
                             chunk.chunk_id, finding.line_start)
                continue
            accepted.append(snapped)
        return accepted

    @staticmethod
    def _snap_to_touched_line(finding: Finding,
                              touched: frozenset[int]) -> Finding | None:
        """Keep, nudge, or drop a finding based on the lines the chunk changed.

        Within a few lines the model has miscounted and the finding is still
        about real code, so it is snapped onto the nearest changed line. Further
        away it is reviewing code it was not shown, and it is dropped.
        """
        if not touched:
            return finding  # nothing to check against (e.g. a deleted file)
        span = finding.line_span
        if span is None:
            return finding  # file-level finding; allowed
        if any(span[0] <= line <= span[1] for line in touched):
            return finding
        nearest = min(touched, key=lambda line: min(abs(line - span[0]),
                                                    abs(line - span[1])))
        distance = min(abs(nearest - span[0]), abs(nearest - span[1]))
        if distance > LINE_SNAP_TOLERANCE:
            return None
        return finding.model_copy(update={"line_start": nearest, "line_end": nearest})
