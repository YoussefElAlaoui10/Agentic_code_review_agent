"""Récupération d'une PR : API GitHub (paginée, cachée, avec backoff) ou diff local.

Deux sources exposent la même interface (``RepoSource``) :

- ``GitHubSource`` : ``GET /repos/{owner}/{repo}/pulls/{n}/files`` et compagnie ;
- ``LocalSource`` : un fichier ``.diff`` et un dossier de dépôt (benchmark hors ligne).
"""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import logging
import os
import random
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import httpx

from .cache import DiskCache, cache_key, default_cache_root
from .diff import parse_unified_diff
from .models import ChangedFile, PRInfo, SkippedFile

log = logging.getLogger(__name__)

API = "https://api.github.com"
PER_PAGE = 100
MAX_FILES = 3000  # limite documentée de l'endpoint /pulls/{n}/files

DEFAULT_SKIP_GLOBS: tuple[str, ...] = (
    # fichiers de verrouillage
    "*.lock",
    "package-lock.json",
    "*/package-lock.json",
    "yarn.lock",
    "*/yarn.lock",
    "pnpm-lock.yaml",
    "*/pnpm-lock.yaml",
    "go.sum",
    "*/go.sum",
    # code généré ou embarqué
    "vendor/*",
    "*/vendor/*",
    "third_party/*",
    "*/third_party/*",
    "node_modules/*",
    "*/node_modules/*",
    "dist/*",
    "build/*",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*_pb2.py",
    "*_pb2_grpc.py",
    "*.generated.*",
    "*/generated/*",
    # binaires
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
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.parquet",
)

PR_URL_RE = re.compile(
    r"^(?:https?://github\.com/)?(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)"
    r"(?:/pull/|#)(?P<n>\d+)(?:/(?:files|commits|checks))?/?(?:[?#].*)?$"
)


class GitHubError(RuntimeError):
    pass


def parse_pr_url(url: str) -> tuple[str, str, int]:
    """Accepte ``https://github.com/o/r/pull/12`` ou ``o/r#12``."""
    m = PR_URL_RE.match(url.strip())
    if not m:
        raise ValueError(f"URL de PR non reconnue : {url!r}")
    return m.group("owner"), m.group("repo"), int(m.group("n"))


def skip_reason(file: ChangedFile, globs: Sequence[str] = DEFAULT_SKIP_GLOBS) -> str | None:
    """Raison d'ignorer un fichier, ou ``None`` s'il doit être revu."""
    path = file.filename
    for pattern in globs:
        if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(PurePosixPath(path).name, pattern):
            return f"ignoré par le motif {pattern!r} (verrou, généré, embarqué ou binaire)"
    if file.status == "removed":
        return "fichier supprimé"
    if not file.patch:
        return "pas de patch (fichier binaire ou diff trop volumineux pour GitHub)"
    return None


def filter_files(
    files: Sequence[ChangedFile], globs: Sequence[str] = DEFAULT_SKIP_GLOBS
) -> tuple[list[ChangedFile], list[SkippedFile]]:
    kept: list[ChangedFile] = []
    skipped: list[SkippedFile] = []
    for f in files:
        reason = skip_reason(f, globs)
        if reason:
            skipped.append(SkippedFile(filename=f.filename, reason=reason))
        else:
            kept.append(f)
    return kept, skipped


def backoff_delay(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    """Backoff exponentiel avec gigue : base·2^attempt, plafonné."""
    return float(min(cap, base * (2**attempt)) * (0.5 + random.random() / 2))


class RepoSource(Protocol):
    """Ce dont l'orchestrateur et les outils des reviewers ont besoin."""

    async def get_pr(self) -> PRInfo: ...
    async def list_files(self) -> list[ChangedFile]: ...
    async def read_file(self, path: str) -> str | None: ...
    async def list_paths(self) -> list[str]: ...
    async def search(self, query: str) -> list[str]: ...


Sleep = Callable[[float], Awaitable[None]]


class GitHubClient:
    """Client REST GitHub minimal : cache disque, pagination, 429/403 et 5xx avec backoff.

    Le jeton vient de ``GITHUB_TOKEN`` et n'est jamais journalisé.
    """

    def __init__(
        self,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_root: Path | None = None,
        max_retries: int = 4,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        token = token if token is not None else os.environ.get("GITHUB_TOKEN")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentic-code-reviewer",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.has_token = bool(token)
        self._client = httpx.AsyncClient(
            base_url=API, headers=headers, transport=transport, timeout=30.0
        )
        self._cache = DiskCache(cache_root, "github")
        self._max_retries = max_retries
        self._sleep = sleep

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        use_cache: bool = True,
    ) -> httpx.Response:
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client.request(method, path, params=params, json=json_body)
            except httpx.TransportError as exc:
                if attempt == self._max_retries:
                    raise GitHubError(f"GitHub injoignable : {exc}") from exc
                await self._sleep(backoff_delay(attempt))
                continue
            limited = resp.status_code == 429 or (
                resp.status_code == 403 and resp.headers.get("x-ratelimit-remaining") == "0"
            )
            if (limited or resp.status_code >= 500) and attempt < self._max_retries:
                retry_after = resp.headers.get("retry-after")
                delay = (
                    float(retry_after)
                    if retry_after and retry_after.isdigit()
                    else (backoff_delay(attempt))
                )
                log.warning(
                    "GitHub %s sur %s, nouvel essai dans %.1fs", resp.status_code, path, delay
                )
                await self._sleep(min(delay, 60.0))
                continue
            return resp
        raise GitHubError("nombre maximal d'essais atteint")  # pragma: no cover

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        key = cache_key("GET", path, repr(sorted((params or {}).items())))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        resp = await self.request("GET", path, params=params)
        if resp.status_code == 404:
            raise GitHubError(f"introuvable : {path}")
        if resp.status_code >= 400:
            raise GitHubError(f"GitHub {resp.status_code} sur {path} : {resp.text[:200]}")
        data = resp.json()
        self._cache.set(key, data)
        return data


class GitHubSource:
    """Une PR GitHub vue comme ``RepoSource``."""

    def __init__(self, pr_url: str, client: GitHubClient | None = None) -> None:
        self.owner, self.repo, self.number = parse_pr_url(pr_url)
        self.url = f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"
        self.client = client or GitHubClient(cache_root=default_cache_root())
        self._pr: PRInfo | None = None
        self._paths: list[str] | None = None

    @property
    def base(self) -> str:
        return f"/repos/{self.owner}/{self.repo}"

    async def get_pr(self) -> PRInfo:
        if self._pr is None:
            data = await self.client.get_json(f"{self.base}/pulls/{self.number}")
            self._pr = PRInfo(
                owner=self.owner,
                repo=self.repo,
                number=self.number,
                title=data.get("title") or "",
                body=data.get("body") or "",
                head_sha=data["head"]["sha"],
                url=self.url,
            )
        return self._pr

    async def list_files(self) -> list[ChangedFile]:
        files: list[ChangedFile] = []
        page = 1
        while len(files) < MAX_FILES:
            batch = await self.client.get_json(
                f"{self.base}/pulls/{self.number}/files",
                params={"per_page": PER_PAGE, "page": page},
            )
            for item in batch:
                files.append(
                    ChangedFile(
                        filename=item["filename"],
                        status=item.get("status", "modified"),
                        additions=item.get("additions", 0),
                        deletions=item.get("deletions", 0),
                        patch=item.get("patch"),
                        previous_filename=item.get("previous_filename"),
                    )
                )
            if len(batch) < PER_PAGE:
                break
            page += 1
        return files

    async def read_file(self, path: str) -> str | None:
        pr = await self.get_pr()
        try:
            data = await self.client.get_json(
                f"{self.base}/contents/{path}", params={"ref": pr.head_sha}
            )
        except GitHubError:
            return None
        if not isinstance(data, dict) or data.get("encoding") != "base64":
            return None
        try:
            return base64.b64decode(data["content"]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None

    async def list_paths(self) -> list[str]:
        if self._paths is None:
            pr = await self.get_pr()
            try:
                data = await self.client.get_json(
                    f"{self.base}/git/trees/{pr.head_sha}", params={"recursive": "1"}
                )
                self._paths = [t["path"] for t in data.get("tree", []) if t.get("type") == "blob"]
            except GitHubError:
                self._paths = []
        return self._paths

    async def search(self, query: str) -> list[str]:
        if not self.client.has_token:
            return ["(recherche indisponible : GITHUB_TOKEN absent)"]
        try:
            data = await self.client.get_json(
                "/search/code",
                params={"q": f"{query} repo:{self.owner}/{self.repo}", "per_page": 10},
            )
        except GitHubError as exc:
            return [f"(recherche impossible : {exc})"]
        return [item["path"] for item in data.get("items", [])]

    async def post_review(self, body: str, comments: list[dict[str, Any]]) -> str:
        """Publie une revue (commentaires en ligne). N'est appelé qu'après confirmation."""
        pr = await self.get_pr()
        resp = await self.client.request(
            "POST",
            f"{self.base}/pulls/{self.number}/reviews",
            json_body={
                "commit_id": pr.head_sha,
                "event": "COMMENT",
                "body": body,
                "comments": comments,
            },
        )
        if resp.status_code >= 400:
            raise GitHubError(f"publication refusée ({resp.status_code}) : {resp.text[:200]}")
        return str(resp.json().get("html_url", ""))


class LocalSource:
    """Un diff local + le dossier du dépôt après changement (mode hors ligne)."""

    def __init__(self, diff_path: Path, repo_root: Path, title: str = "") -> None:
        self.diff_path = Path(diff_path)
        self.root = Path(repo_root).resolve()
        self.title = title or self.diff_path.stem

    async def get_pr(self) -> PRInfo:
        return PRInfo(
            owner="local", repo=self.root.name, number=0, title=self.title, url=str(self.diff_path)
        )

    async def list_files(self) -> list[ChangedFile]:
        return parse_unified_diff(self.diff_path.read_text(encoding="utf-8"))

    def _safe(self, path: str) -> Path | None:
        target = (self.root / path).resolve()
        return target if self.root in target.parents or target == self.root else None

    async def read_file(self, path: str) -> str | None:
        target = self._safe(path)
        if target is None or not target.is_file():
            return None
        try:
            return target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    async def list_paths(self) -> list[str]:
        return [p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()]

    async def search(self, query: str) -> list[str]:
        hits: list[str] = []
        for rel in await self.list_paths():
            text = await self.read_file(rel)
            if text and query in text:
                hits.append(rel)
            if len(hits) >= 10:
                break
        return hits
