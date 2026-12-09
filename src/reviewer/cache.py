"""Cache disque très simple, indexé par un hash de la requête.

Sert à rendre le benchmark reproductible et bon marché : une même requête GitHub
ou un même appel LLM (modèle + prompts identiques) n'est payé qu'une fois.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


def cache_key(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


class DiskCache:
    """Stocke des valeurs JSON dans ``<root>/<namespace>/<hash>.json``."""

    def __init__(self, root: Path | str | None, namespace: str) -> None:
        self.enabled = root is not None
        self.dir = Path(root or ".") / namespace

    def get(self, key: str) -> Any | None:
        if not self.enabled:
            return None
        path = self.dir / f"{key}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def set(self, key: str, value: Any) -> None:
        if not self.enabled:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f"{key}.json.tmp"
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.dir / f"{key}.json")


def default_cache_root() -> Path | None:
    """Racine du cache : ``REVIEWER_CACHE_DIR`` ou ``.cache`` ; ``off`` désactive."""
    value = os.environ.get("REVIEWER_CACHE_DIR", ".cache")
    return None if value.lower() in {"", "off", "0", "none"} else Path(value)
