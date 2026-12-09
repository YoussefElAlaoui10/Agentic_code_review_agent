"""Cache disque JSON, indexé par un hash de la clé (GitHub et LLM).

Rend le benchmark reproductible et peu coûteux. Les secrets ne font jamais
partie de la clé ni du contenu mis en cache.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_CACHE_DIR = Path(os.environ.get("REVIEWER_CACHE_DIR", ".cache"))


def hash_key(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


class DiskCache:
    """Stockage clé → JSON dans `<root>/<namespace>/<hash[:2]>/<hash>.json`."""

    def __init__(self, root: Path | str = DEFAULT_CACHE_DIR, namespace: str = "default") -> None:
        self.dir = Path(root) / namespace
        self.enabled = True

    def _path(self, key: str) -> Path:
        return self.dir / key[:2] / f"{key}.json"

    def get(self, key: str) -> Any | None:
        if not self.enabled:
            return None
        path = self._path(key)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def set(self, key: str, value: Any) -> None:
        if not self.enabled:
            return
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
