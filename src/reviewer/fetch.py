"""Récupération d'une PR GitHub et découpage des patchs en morceaux.

- `GET /repos/{owner}/{repo}/pulls/{n}` et `/pulls/{n}/files` (paginé), via httpx.
- Gestion du rate limiting (429 / 403 avec quota épuisé), des erreurs 5xx et des
  timeouts, avec attente exponentielle.
- Cache disque des réponses (clé = URL + SHA de tête, jamais le token).
- Filtrage des fichiers binaires, lockfiles, fichiers générés ou vendorisés.
- Découpage des gros patchs par hunk sous un budget de tokens.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import math
import os
import random
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any

import httpx

from reviewer.cache import DiskCache, hash_key
from reviewer.models import ChangedFile, Chunk, PullRequestInfo, PullRequestRef, SkippedFile

log = logging.getLogger(__name__)

API_ROOT = "https://api.github.com"
PER_PAGE = 100
# L'endpoint /pulls/{n}/files ne renvoie jamais plus de 3000 fichiers.
MAX_FILES = 3000

DEFAULT_IGNORE_GLOBS: tuple[str, ...] = (
    # Lockfiles
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "uv.lock",
    "Cargo.lock",
    "go.sum",
    "composer.lock",
    "Gemfile.lock",
    # Généré / minifié
    "*.min.js",
    "*.min.css",
    "*.map",
    "*_pb2.py",
    "*_pb2_grpc.py",
    "*.pb.go",
    "*.generated.*",
    "*/generated/*",
    "generated/*",
    # Vendorisé / dépendances
    "vendor/*",
    "*/vendor/*",
    "third_party/*",
    "*/third_party/*",
    "node_modules/*",
    "*/node_modules/*",
    "dist/*",
    "build/*",
    # Binaires courants (GitHub ne fournit de toute façon pas de patch)
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.ico",
    "*.pdf",
    "*.zip",
    "*.gz",
    "*.whl",
    "*.so",
    "*.dll",
    "*.exe",
    "*.ipynb",
)

PR_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/pull/(?P<number>\d+)"
)
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


class GitHubError(RuntimeError):
    """Erreur non récupérable de l'API GitHub."""


def parse_pr_url(url: str) -> PullRequestRef:
    """Extrait owner/repo/numéro d'une URL de PR (accepte aussi `owner/repo#n`)."""
    url = url.strip()
    match = PR_URL_RE.match(url)
    if match:
        return PullRequestRef(owner=match["owner"], repo=match["repo"], number=int(match["number"]))
    short = re.fullmatch(r"([\w.-]+)/([\w.-]+)#(\d+)", url)
    if short:
        return PullRequestRef(owner=short[1], repo=short[2], number=int(short[3]))
    raise ValueError(f"URL de pull request GitHub invalide : {url!r}")


# --------------------------------------------------------------------------- client


SleepFn = Callable[[float], Awaitable[None]]


class GitHubClient:
    """Client asynchrone minimal de l'API REST GitHub, avec cache et retries."""

    def __init__(
        self,
        token: str | None = None,
        *,
        cache: DiskCache | None = None,
        http: httpx.AsyncClient | None = None,
        max_retries: int = 5,
        backoff_base: float = 1.0,
        max_backoff: float = 60.0,
        timeout: float = 30.0,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        token = token if token is not None else os.environ.get("GITHUB_TOKEN")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentic-code-reviewer",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(base_url=API_ROOT, timeout=timeout)
        self._http.headers.update(headers)
        self._cache = cache
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._max_backoff = max_backoff
        self._sleep = sleep

    async def __aenter__(self) -> GitHubClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    # -- bas niveau ---------------------------------------------------------

    def _retry_delay(self, response: httpx.Response | None, attempt: int) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                return min(float(retry_after), self._max_backoff)
            reset = response.headers.get("X-RateLimit-Reset")
            if response.headers.get("X-RateLimit-Remaining") == "0" and reset and reset.isdigit():
                return min(max(float(reset) - time.time(), 1.0), self._max_backoff)
        delay: float = self._backoff_base * (2**attempt)
        return min(delay + random.uniform(0, self._backoff_base), self._max_backoff)

    @staticmethod
    def _is_retryable(response: httpx.Response) -> bool:
        if response.status_code == 429 or response.status_code >= 500:
            return True
        # 403 « secondary rate limit » ou quota primaire épuisé.
        return response.status_code == 403 and (
            response.headers.get("X-RateLimit-Remaining") == "0"
            or "rate limit" in response.text.lower()
        )

    async def _request(
        self, path: str, *, params: dict[str, Any] | None = None, accept: str | None = None
    ) -> httpx.Response:
        headers = {"Accept": accept} if accept else None
        last_error: str = ""
        for attempt in range(self._max_retries + 1):
            response: httpx.Response | None = None
            try:
                response = await self._http.get(path, params=params, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if not self._is_retryable(response):
                    return response
                last_error = f"HTTP {response.status_code}"
            if attempt == self._max_retries:
                break
            delay = self._retry_delay(response, attempt)
            log.warning(
                "GitHub %s : %s, nouvelle tentative dans %.1fs (%d/%d)",
                path,
                last_error,
                delay,
                attempt + 1,
                self._max_retries,
            )
            await self._sleep(delay)
        raise GitHubError(
            f"Échec de GET {path} après {self._max_retries} tentatives ({last_error})"
        )

    async def _get_json(
        self, path: str, *, params: dict[str, Any] | None = None, cache_tag: str = ""
    ) -> Any:
        key = hash_key("json", path, repr(sorted((params or {}).items())), cache_tag)
        if self._cache is not None and (cached := self._cache.get(key)) is not None:
            return cached
        response = await self._request(path, params=params)
        if response.status_code >= 400:
            raise GitHubError(f"GET {path} → HTTP {response.status_code} : {response.text[:200]}")
        data = response.json()
        if self._cache is not None:
            self._cache.set(key, data)
        return data

    # -- API ---------------------------------------------------------------

    async def get_pull(self, ref: PullRequestRef) -> PullRequestInfo:
        data = await self._get_json(f"/repos/{ref.full_name}/pulls/{ref.number}")
        return PullRequestInfo(
            ref=ref,
            title=data.get("title") or "",
            body=data.get("body") or "",
            head_sha=data["head"]["sha"],
            base_sha=data["base"]["sha"],
        )

    async def list_files(self, ref: PullRequestRef, head_sha: str = "") -> list[ChangedFile]:
        """Liste paginée des fichiers modifiés. `head_sha` fige la clé de cache."""
        files: list[ChangedFile] = []
        page = 1
        while len(files) < MAX_FILES:
            batch = await self._get_json(
                f"/repos/{ref.full_name}/pulls/{ref.number}/files",
                params={"per_page": PER_PAGE, "page": page},
                cache_tag=head_sha,
            )
            files.extend(ChangedFile.model_validate(item) for item in batch)
            if len(batch) < PER_PAGE:
                break
            page += 1
        return files

    async def get_file(self, ref: PullRequestRef, path: str, sha: str) -> str | None:
        """Contenu brut d'un fichier à un commit donné, ou None s'il n'existe pas."""
        key = hash_key("raw", ref.full_name, path, sha)
        if self._cache is not None and (cached := self._cache.get(key)) is not None:
            return str(cached["text"]) if cached["text"] is not None else None
        response = await self._request(
            f"/repos/{ref.full_name}/contents/{path}",
            params={"ref": sha},
            accept="application/vnd.github.raw+json",
        )
        if response.status_code == 404:
            text: str | None = None
        elif response.status_code >= 400:
            raise GitHubError(f"Lecture de {path}@{sha[:7]} → HTTP {response.status_code}")
        else:
            text = response.text
        if self._cache is not None:
            self._cache.set(key, {"text": text})
        return text

    async def create_review(
        self,
        ref: PullRequestRef,
        *,
        commit_id: str,
        body: str,
        comments: list[dict[str, Any]],
    ) -> str:
        """Publie une review (événement COMMENT) et renvoie son URL.

        Une seule tentative : une écriture ne doit jamais être dupliquée par un retry.
        """
        response = await self._http.post(
            f"/repos/{ref.full_name}/pulls/{ref.number}/reviews",
            json={"commit_id": commit_id, "body": body, "event": "COMMENT", "comments": comments},
        )
        if response.status_code >= 400:
            raise GitHubError(
                f"Publication de la review → HTTP {response.status_code} : {response.text[:300]}"
            )
        return str(response.json().get("html_url", ""))


# --------------------------------------------------------------------------- filtrage


def commentable_lines(patch: str) -> set[int]:
    """Numéros de ligne (nouvelle version) commentables dans un patch : `+` et contexte."""
    lines: set[int] = set()
    new_line: int | None = None
    for line in patch.splitlines():
        match = HUNK_RE.match(line)
        if match:
            new_line = int(match[3])
        elif new_line is not None and line[:1] in ("+", " "):
            lines.add(new_line)
            new_line += 1
    return lines


def is_ignored(filename: str, globs: Sequence[str]) -> str | None:
    """Renvoie le motif qui exclut le fichier, ou None."""
    basename = filename.rsplit("/", 1)[-1]
    for pattern in globs:
        if fnmatch.fnmatch(filename, pattern) or fnmatch.fnmatch(basename, pattern):
            return pattern
    return None


def filter_files(
    files: Sequence[ChangedFile], ignore_globs: Sequence[str] = DEFAULT_IGNORE_GLOBS
) -> tuple[list[ChangedFile], list[SkippedFile]]:
    kept: list[ChangedFile] = []
    skipped: list[SkippedFile] = []
    for f in files:
        if pattern := is_ignored(f.filename, ignore_globs):
            skipped.append(
                SkippedFile(filename=f.filename, reason=f"ignoré par le motif {pattern!r}")
            )
        elif f.status == "removed":
            skipped.append(SkippedFile(filename=f.filename, reason="fichier supprimé"))
        elif not f.patch:
            reason = (
                "aucune modification de contenu"
                if f.additions == 0 and f.deletions == 0
                else "pas de patch (binaire ou diff trop volumineux pour GitHub)"
            )
            skipped.append(SkippedFile(filename=f.filename, reason=reason))
        else:
            kept.append(f)
    return kept, skipped


# --------------------------------------------------------------------------- découpage


def estimate_tokens(text: str) -> int:
    """Estimation grossière (≈ 4 caractères par token), suffisante pour un budget."""
    return math.ceil(len(text) / 4)


@dataclass
class _Hunk:
    header_suffix: str
    old_start: int
    new_start: int
    lines: list[str]

    def render(self) -> str:
        old_count = sum(1 for ln in self.lines if ln[:1] in ("-", " "))
        new_count = sum(1 for ln in self.lines if ln[:1] in ("+", " "))
        header = (
            f"@@ -{self.old_start},{old_count} +{self.new_start},{new_count} @@{self.header_suffix}"
        )
        return "\n".join([header, *self.lines])

    def new_range(self) -> tuple[int, int] | None:
        new_count = sum(1 for ln in self.lines if ln[:1] in ("+", " "))
        if new_count == 0:
            return None
        return self.new_start, self.new_start + new_count - 1


def parse_hunks(patch: str) -> list[_Hunk]:
    hunks: list[_Hunk] = []
    preamble: list[str] = []
    for line in patch.splitlines():
        match = HUNK_RE.match(line)
        if match:
            hunks.append(
                _Hunk(
                    header_suffix=match[5],
                    old_start=int(match[1]),
                    new_start=int(match[3]),
                    lines=[],
                )
            )
        elif hunks:
            hunks[-1].lines.append(line)
        else:
            preamble.append(line)
    if not hunks and preamble:
        # Patch sans en-tête de hunk : on le garde tel quel.
        hunks.append(_Hunk(header_suffix="", old_start=1, new_start=1, lines=preamble))
    return hunks


def _split_hunk(hunk: _Hunk, max_tokens: int) -> list[_Hunk]:
    """Coupe un hunk trop gros en sous-hunks valides (en-têtes recalculés)."""
    pieces: list[_Hunk] = []
    old_line, new_line = hunk.old_start, hunk.new_start
    current = _Hunk(hunk.header_suffix, old_line, new_line, [])
    size = 0
    for line in hunk.lines:
        cost = estimate_tokens(line + "\n")
        if current.lines and size + cost > max_tokens:
            pieces.append(current)
            current = _Hunk(hunk.header_suffix, old_line, new_line, [])
            size = 0
        current.lines.append(line)
        size += cost
        prefix = line[:1]
        if prefix in ("-", " "):
            old_line += 1
        if prefix in ("+", " "):
            new_line += 1
    if current.lines:
        pieces.append(current)
    return pieces


def split_patch(filename: str, patch: str, max_tokens: int = 3000) -> list[Chunk]:
    """Regroupe les hunks d'un patch en morceaux de moins de `max_tokens` tokens.

    Un hunk qui dépasse à lui seul le budget est coupé en sous-hunks ; les morceaux
    concernés sont marqués `partial=True` (le reviewer en est averti).
    """
    groups: list[tuple[list[_Hunk], bool]] = []
    current: list[_Hunk] = []
    size = 0
    for hunk in parse_hunks(patch):
        cost = estimate_tokens(hunk.render())
        if cost > max_tokens:
            if current:
                groups.append((current, False))
                current, size = [], 0
            groups.extend(([piece], True) for piece in _split_hunk(hunk, max_tokens))
            continue
        if current and size + cost > max_tokens:
            groups.append((current, False))
            current, size = [], 0
        current.append(hunk)
        size += cost
    if current:
        groups.append((current, False))

    chunks: list[Chunk] = []
    for index, (hunks, partial) in enumerate(groups):
        ranges = [r for h in hunks if (r := h.new_range()) is not None]
        chunks.append(
            Chunk(
                file=filename,
                index=index,
                total=len(groups),
                patch="\n".join(h.render() for h in hunks),
                line_start=min(r[0] for r in ranges) if ranges else None,
                line_end=max(r[1] for r in ranges) if ranges else None,
                partial=partial,
            )
        )
    return chunks


# --------------------------------------------------------------------------- façade


@dataclass
class FetchedPullRequest:
    info: PullRequestInfo
    files: list[ChangedFile]
    skipped: list[SkippedFile]
    chunks: list[Chunk]


async def fetch_pull_request(
    client: GitHubClient,
    pr_url: str,
    *,
    ignore_globs: Sequence[str] = DEFAULT_IGNORE_GLOBS,
    max_chunk_tokens: int = 3000,
) -> FetchedPullRequest:
    """Récupère la PR, filtre les fichiers et découpe les patchs."""
    ref = parse_pr_url(pr_url)
    info = await client.get_pull(ref)
    all_files = await client.list_files(ref, head_sha=info.head_sha)
    kept, skipped = filter_files(all_files, ignore_globs)
    chunks = [
        chunk
        for f in kept
        for chunk in split_patch(f.filename, f.patch or "", max_tokens=max_chunk_tokens)
    ]
    return FetchedPullRequest(info=info, files=kept, skipped=skipped, chunks=chunks)


# --------------------------------------------------------------------------- diff local


_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def parse_unified_diff(text: str) -> list[ChangedFile]:
    """Découpe la sortie de `git diff` en fichiers modifiés (même forme que l'API GitHub)."""
    files: list[ChangedFile] = []
    current: dict[str, Any] | None = None
    patch_lines: list[str] = []

    def flush() -> None:
        if current is None:
            return
        patch = "\n".join(patch_lines)
        current["patch"] = patch or None
        current["additions"] = sum(1 for ln in patch_lines if ln.startswith("+"))
        current["deletions"] = sum(1 for ln in patch_lines if ln.startswith("-"))
        files.append(ChangedFile.model_validate(current))

    for line in text.replace("\r\n", "\n").splitlines():
        header = _DIFF_HEADER.match(line)
        if header:
            flush()
            current = {"filename": header[2], "status": "modified"}
            patch_lines = []
        elif current is None:
            continue
        elif patch_lines or line.startswith("@@"):
            patch_lines.append(line)
        elif line.startswith("new file mode") or line == "--- /dev/null":
            current["status"] = "added"
        elif line.startswith("deleted file mode") or line == "+++ /dev/null":
            current["status"] = "removed"
        elif line.startswith("rename from "):
            current["status"] = "renamed"
            current["previous_filename"] = line.removeprefix("rename from ")
    flush()
    return files


def local_pull_request(
    diff: str,
    *,
    name: str,
    title: str = "",
    body: str = "",
    ignore_globs: Sequence[str] = DEFAULT_IGNORE_GLOBS,
    max_chunk_tokens: int = 3000,
) -> FetchedPullRequest:
    """PR « locale » construite à partir d'un diff (benchmark hors ligne, sans GitHub)."""
    info = PullRequestInfo(
        ref=PullRequestRef(owner="local", repo=name, number=0),
        title=title,
        body=body,
        head_sha="local",
        base_sha="local",
    )
    kept, skipped = filter_files(parse_unified_diff(diff), ignore_globs)
    chunks = [
        chunk
        for f in kept
        for chunk in split_patch(f.filename, f.patch or "", max_tokens=max_chunk_tokens)
    ]
    return FetchedPullRequest(info=info, files=kept, skipped=skipped, chunks=chunks)
