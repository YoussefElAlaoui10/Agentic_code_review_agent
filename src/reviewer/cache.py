"""Content-addressed disk cache, shared by the GitHub fetcher and the LLM client.

Why it exists: the benchmark replays the same PRs many times (sequential vs
parallel, several confidence thresholds). Without a cache that is 10-20 real
GitHub calls and hundreds of paid LLM calls per run, and the numbers stop being
reproducible because the model's answers drift.

Keys are a SHA-256 of the logical request, so a changed prompt or a changed URL
is automatically a different entry -- no manual invalidation.

Not thread-safe by design: writes go to a temporary file and are then renamed,
which is atomic on POSIX, so concurrent writers cannot produce a torn entry.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FALLBACK_CACHE_DIR = Path.home() / ".cache" / "reviewer"


def default_cache_dir() -> Path:
    """Resolve the cache location, reading the environment *when called*.

    This used to be a module-level constant, which read REVIEWER_CACHE_DIR at
    import time. Anything that set the variable afterwards -- a test fixture, a
    benchmark run -- was silently ignored, so the test suite wrote into the
    developer's real cache and then read stale entries back: one test cached a
    200 for a pull request and a later test expecting a 404 saw the cached 200
    instead. Resolving lazily keeps the variable meaningful.
    """
    configured = os.environ.get("REVIEWER_CACHE_DIR")
    return Path(configured) if configured else FALLBACK_CACHE_DIR


def cache_key(namespace: str, payload: Any) -> str:
    """Stable key for any JSON-serialisable payload.

    `sort_keys` matters: dict ordering must not change the key, or a cache entry
    would be missed every time Python happened to build the payload differently.
    """
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return f"{namespace}/{digest[:2]}/{digest[2:]}"


class DiskCache:
    """A JSON blob store. `enabled=False` turns every operation into a no-op."""

    def __init__(self, directory: Path | str | None = None, *, enabled: bool = True) -> None:
        self.directory = (Path(directory) if directory is not None
                          else default_cache_dir())
        self.enabled = enabled
        self.hits = 0
        self.misses = 0
        self.writes = 0

    def path_for(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, key: str) -> Any | None:
        if not self.enabled:
            return None
        path = self.path_for(key)
        try:
            with path.open(encoding="utf-8") as fh:
                value = json.load(fh)
        except FileNotFoundError:
            self.misses += 1
            return None
        except (json.JSONDecodeError, OSError) as exc:
            # A corrupt entry must degrade to a miss, never crash a run.
            logger.warning("cache entry %s unreadable (%s); treating as a miss", key, exc)
            self.misses += 1
            return None
        self.hits += 1
        return value

    def set(self, key: str, value: Any) -> None:
        if not self.enabled:
            return
        path = self.path_for(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Write-then-rename: a crash mid-write leaves the old entry intact
            # instead of a half-written file that would later fail to parse.
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
            ) as tmp:
                json.dump(value, tmp, ensure_ascii=False)
                tmp_path = Path(tmp.name)
            tmp_path.replace(path)
            self.writes += 1
        except OSError as exc:
            logger.warning("could not write cache entry %s (%s); continuing", key, exc)

    def stats(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses, "writes": self.writes}
