"""Fetching the review target, and splitting it into reviewable chunks.

Pipeline: PR URL -> GitHub REST (paginated, cached) -> ChangedFile list ->
skip-list filtering -> unified-diff parsing -> chunks under a token budget.

Secrets: the token is read from the environment only, is never written to the
cache key, and never appears in a log line or an exception message.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .cache import DiskCache, cache_key
from .models import ChangedFile, Chunk, Hunk, PRRef, PullRequest

logger = logging.getLogger(__name__)

GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")
API_VERSION = "2022-11-28"
PER_PAGE = 100

_PR_URL_RE = re.compile(r"github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/pull/(\d+)")
_PR_SHORT_RE = re.compile(r"^([\w.-]+)/([\w.-]+?)(?:\.git)?(?:#|/pull/)(\d+)$")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

# Reviewing these burns tokens for nothing. Overridable via --skip-glob.
DEFAULT_SKIP_GLOBS: tuple[str, ...] = (
    # lockfiles and dependency manifests
    "**/package-lock.json", "**/yarn.lock", "**/pnpm-lock.yaml",
    "**/poetry.lock", "**/uv.lock", "**/Pipfile.lock", "**/Cargo.lock",
    "**/go.sum", "**/composer.lock", "**/Gemfile.lock",
    # generated and vendored
    "**/vendor/**", "**/node_modules/**", "**/dist/**", "**/build/**",
    "**/.venv/**", "**/__pycache__/**", "**/*_pb2.py", "**/*_pb2_grpc.py",
    "**/*.generated.*", "**/migrations/**",
    # minified or compiled assets
    "**/*.min.js", "**/*.min.css", "**/*.map",
    # binary-ish by extension (belt and braces; the API also omits their patch)
    "**/*.png", "**/*.jpg", "**/*.jpeg", "**/*.gif", "**/*.ico", "**/*.svg",
    "**/*.pdf", "**/*.zip", "**/*.gz", "**/*.whl", "**/*.so", "**/*.dylib",
    "**/*.dll", "**/*.woff", "**/*.woff2", "**/*.ttf", "**/*.eot",
    "**/*.parquet", "**/*.pickle", "**/*.pkl", "**/*.npy", "**/*.h5",
)

DEFAULT_TOKEN_BUDGET = 6000


class FetchError(RuntimeError):
    """The PR could not be resolved or fetched. Message is safe to show a user."""


# --------------------------------------------------------------------------- #
# Target parsing
# --------------------------------------------------------------------------- #

def parse_pr_target(target: str) -> PRRef:
    """Accept a PR URL, `owner/repo#123`, or `owner/repo/pull/123`."""
    candidate = target.strip().rstrip("/")
    match = _PR_URL_RE.search(candidate) or _PR_SHORT_RE.match(candidate)
    if match is None:
        raise FetchError(
            f"cannot parse {target!r} as a pull request. Expected "
            "https://github.com/owner/repo/pull/123 or owner/repo#123"
        )
    return PRRef(owner=match.group(1), repo=match.group(2), number=int(match.group(3)))


# --------------------------------------------------------------------------- #
# Token estimation
# --------------------------------------------------------------------------- #

class TokenCounter:
    """Pluggable token estimate.

    Deliberately provider-agnostic: `tiktoken` is OpenAI-specific and would make
    chunk boundaries depend on which model is configured, so the benchmark would
    not be comparable across providers. ~4 characters per token is close enough
    for budgeting, and a real tokeniser can be substituted here.
    """

    def __init__(self, chars_per_token: float = 4.0) -> None:
        self.chars_per_token = chars_per_token

    def count(self, text: str) -> int:
        return max(1, int(len(text) / self.chars_per_token))


# --------------------------------------------------------------------------- #
# Diff parsing
# --------------------------------------------------------------------------- #

def parse_hunks(patch: str | None) -> tuple[Hunk, ...]:
    """Split a single file's patch body into hunks with absolute line numbers."""
    if not patch:
        return ()
    hunks: list[Hunk] = []
    header: tuple[int, int, int, int] | None = None
    body: list[str] = []

    def flush() -> None:
        if header is not None:
            hunks.append(Hunk(
                old_start=header[0], old_count=header[1],
                new_start=header[2], new_count=header[3],
                lines=tuple(body),
            ))

    for line in patch.splitlines():
        match = _HUNK_RE.match(line)
        if match:
            flush()
            body = []
            header = (int(match.group(1)), int(match.group(2) or 1),
                      int(match.group(3)), int(match.group(4) or 1))
            continue
        if header is None:
            continue  # diff preamble (index/---/+++)
        if line.startswith(("+++", "---", "\\")):
            continue  # file markers and "\ No newline at end of file"
        body.append(line)
    flush()
    return tuple(hunks)


# --------------------------------------------------------------------------- #
# Filtering and chunking
# --------------------------------------------------------------------------- #

def should_skip(filename: str, skip_globs: tuple[str, ...] = DEFAULT_SKIP_GLOBS) -> str | None:
    """Return the reason to skip `filename`, or None to review it."""
    for pattern in skip_globs:
        # Match the bare pattern too: fnmatch's "**/" does not match a file at
        # the repository root, so "**/uv.lock" alone would miss "uv.lock".
        bare = pattern.removeprefix("**/")
        if fnmatch.fnmatch(filename, pattern) or fnmatch.fnmatch(filename, bare):
            return f"matches skip pattern {pattern}"
    return None


def split_into_chunks(
    file: ChangedFile,
    *,
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    counter: TokenCounter | None = None,
) -> list[Chunk]:
    """Group a file's hunks into chunks that each fit the budget.

    Hunks are never split internally: half a hunk has a dangling context and a
    reviewer cannot judge it. A single hunk larger than the budget is therefore
    emitted alone and oversized -- truncating it would hide real changed lines,
    which is worse than one long prompt.
    """
    counter = counter or TokenCounter()
    if not file.hunks:
        return []

    groups: list[list[Hunk]] = []
    current: list[Hunk] = []
    current_tokens = 0

    for hunk in file.hunks:
        cost = counter.count(hunk.to_text())
        if current and current_tokens + cost > token_budget:
            groups.append(current)
            current, current_tokens = [], 0
        current.append(hunk)
        current_tokens += cost
    if current:
        groups.append(current)

    total = len(groups)
    return [
        Chunk(
            file=file, hunks=tuple(group), index=i, total=total,
            est_tokens=sum(counter.count(h.to_text()) for h in group),
        )
        for i, group in enumerate(groups)
    ]


def build_chunks(
    pr: PullRequest,
    *,
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    counter: TokenCounter | None = None,
) -> list[Chunk]:
    """Chunk every reviewable file of the PR, largest file first.

    Largest-first matters once the reviewers run under a bounded semaphore:
    starting the long tasks last leaves the pool idle at the tail end.
    """
    counter = counter or TokenCounter()
    chunks: list[Chunk] = []
    for file in sorted(pr.files, key=lambda f: -(f.additions + f.deletions)):
        chunks.extend(split_into_chunks(file, token_budget=token_budget, counter=counter))
    return chunks


# --------------------------------------------------------------------------- #
# GitHub client
# --------------------------------------------------------------------------- #

@dataclass
class FetchResult:
    pr: PullRequest
    elapsed_s: float = 0.0
    cache_hits: int = 0
    requests_made: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)


class GitHubFetcher:
    """Reads a PR's metadata and per-file diffs.

    Uses httpx directly rather than PyGithub: only two endpoints are needed, the
    responses go through the disk cache keyed by URL, and the async client is the
    same one the rest of the pipeline already depends on.
    """

    def __init__(
        self,
        *,
        token: str | None = None,
        cache: DiskCache | None = None,
        skip_globs: tuple[str, ...] = DEFAULT_SKIP_GLOBS,
        timeout: float = 30.0,
        max_files: int = 300,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        # Environment only; never a constructor default that could get logged.
        self._token = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        self.cache = cache or DiskCache(enabled=False)
        self.skip_globs = skip_globs
        self.timeout = timeout
        self.max_files = max_files
        self._client = client
        self._owns_client = client is None

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "agentic-code-review/0.1",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> GitHubFetcher:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def _get_json(self, path: str, result: FetchResult) -> object:
        """GET an API path, via the cache. The token is never part of the key."""
        key = cache_key("github", {"path": path, "api": GITHUB_API})
        cached = self.cache.get(key)
        if cached is not None:
            result.cache_hits += 1
            return cached

        client = await self._get_client()
        url = f"{GITHUB_API}{path}"
        try:
            response = await client.get(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise FetchError(f"cannot reach GitHub for {path}: {type(exc).__name__}") from exc
        result.requests_made += 1

        if response.status_code == 404:
            raise FetchError(
                f"{path} returned 404: the pull request does not exist, or the "
                "repository is private and GITHUB_TOKEN is not set."
            )
        if response.status_code == 403 and "rate limit" in response.text.lower():
            hint = ("set GITHUB_TOKEN to raise the limit from 60 to 5000 requests/hour"
                    if not self._token else "wait for the rate-limit window to reset")
            raise FetchError(f"GitHub rate limit reached while fetching {path}; {hint}")
        if response.status_code == 401:
            raise FetchError(
                "GitHub rejected the credentials (401). Check GITHUB_TOKEN; its "
                "value is never logged by this tool."
            )
        if response.status_code >= 400:
            raise FetchError(f"GitHub returned {response.status_code} for {path}")

        payload = response.json()
        self.cache.set(key, payload)
        return payload

    async def fetch(self, ref: PRRef) -> FetchResult:
        """Fetch PR metadata and all changed files, following pagination."""
        started = time.perf_counter()
        result = FetchResult(pr=PullRequest(ref=ref), elapsed_s=0.0)

        meta = await self._get_json(ref.api_path, result)
        if not isinstance(meta, dict):
            raise FetchError(f"unexpected payload for {ref.api_path}")

        files: list[ChangedFile] = []
        skipped: list[tuple[str, str]] = []
        page = 1
        while len(files) < self.max_files:
            path = f"{ref.api_path}/files?per_page={PER_PAGE}&page={page}"
            payload = await self._get_json(path, result)
            if not isinstance(payload, list):
                raise FetchError(f"unexpected payload for {path}")
            if not payload:
                break

            for item in payload:
                filename = item.get("filename") or ""
                if not filename:
                    continue
                reason = should_skip(filename, self.skip_globs)
                if reason is not None:
                    skipped.append((filename, reason))
                    continue
                patch = item.get("patch")
                if not patch:
                    # The API omits `patch` for binary files and for diffs it
                    # considers too large. Either way there is nothing to review.
                    skipped.append((
                        filename,
                        "no patch in the API response (binary, or diff too large)",
                    ))
                    continue
                files.append(ChangedFile(
                    filename=filename,
                    status=item.get("status") or "modified",
                    additions=int(item.get("additions") or 0),
                    deletions=int(item.get("deletions") or 0),
                    changes=int(item.get("changes") or 0),
                    patch=patch,
                    sha=item.get("sha"),
                    previous_filename=item.get("previous_filename"),
                    hunks=parse_hunks(patch),
                ))
                if len(files) >= self.max_files:
                    logger.warning(
                        "stopping at max_files=%d; the PR has more changed files",
                        self.max_files,
                    )
                    break

            if len(payload) < PER_PAGE:
                break
            page += 1

        head = meta.get("head") or {}
        base = meta.get("base") or {}
        user = meta.get("user") or {}
        result.pr = PullRequest(
            ref=ref,
            title=meta.get("title") or "",
            body=(meta.get("body") or "")[:8000],
            head_sha=head.get("sha") or "",
            base_sha=base.get("sha") or "",
            author=user.get("login") or "",
            files=tuple(files),
            skipped=tuple(skipped),
        )
        result.skipped = skipped
        result.elapsed_s = time.perf_counter() - started
        return result

    async def read_file(self, ref: PRRef, path: str, git_ref: str) -> str | None:
        """Full file content at a ref, for the `read_file` reviewer tool.

        Returns None rather than raising when the file is absent: at the head ref
        a deleted or renamed path legitimately does not exist, and a reviewer
        tool must be able to learn that without aborting the review.
        """
        result = FetchResult(pr=PullRequest(ref=ref))
        api_path = f"/repos/{ref.owner}/{ref.repo}/contents/{path}?ref={git_ref}"
        try:
            payload = await self._get_json(api_path, result)
        except FetchError:
            return None
        if not isinstance(payload, dict) or payload.get("encoding") != "base64":
            return None
        import base64
        try:
            return base64.b64decode(payload.get("content") or "").decode("utf-8", "replace")
        except (ValueError, TypeError):
            return None


def load_local_diff(path: str | Path) -> PullRequest:
    """Parse a local `git diff` output, so the tool is usable with no network."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    files: list[ChangedFile] = []
    current: str | None = None
    status = "modified"
    buf: list[str] = []

    def flush() -> None:
        if current is None:
            return
        patch = "\n".join(buf)
        files.append(ChangedFile(
            filename=current, status=status,  # type: ignore[arg-type]
            additions=sum(1 for ln in buf if ln.startswith("+") and not ln.startswith("+++")),
            deletions=sum(1 for ln in buf if ln.startswith("-") and not ln.startswith("---")),
            patch=patch, hunks=parse_hunks(patch),
        ))

    for line in text.splitlines():
        header = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
        if header:
            flush()
            current, status, buf = header.group(2), "modified", []
            continue
        if current is None:
            continue
        if line.startswith("new file mode"):
            status = "added"
        elif line.startswith("deleted file mode"):
            status = "removed"
        elif line.startswith("rename to "):
            status = "renamed"
        buf.append(line)
    flush()

    if not files:
        raise FetchError(
            f"no reviewable file found in {path}. Expected a unified diff with "
            "'diff --git a/... b/...' headers."
        )
    return PullRequest(ref=PRRef(owner="local", repo="diff", number=1),
                       title=f"local diff {path}", files=tuple(files))
