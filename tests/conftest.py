"""Shared fixtures. No test in the default run touches the network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from reviewer.cache import DiskCache

FIXTURES = Path(__file__).parent / "fixtures"

SAMPLE_PATCH = """@@ -10,6 +10,13 @@ class Cache:
         self._lock = threading.Lock()
 
+    def put(self, key, value):
+        self._lock.acquire()
+        self._store[key] = value
+        self._lock.release()
+
+    def get(self, key):
+        if self._store.get(key) == None:
+            return None
     def clear(self):
         self._store.clear()"""

SECOND_PATCH = """@@ -1,3 +1,6 @@
 import os
+
+def fetch(urls, seen=[]):
+    return [u for u in urls]"""


def pr_files_payload() -> list[dict[str, Any]]:
    """A realistic /pulls/{n}/files page, including entries that must be skipped."""
    return [
        {"filename": "app/cache.py", "status": "modified", "additions": 8,
         "deletions": 0, "changes": 8, "patch": SAMPLE_PATCH, "sha": "aaa"},
        {"filename": "app/fetcher.py", "status": "added", "additions": 4,
         "deletions": 0, "changes": 4, "patch": SECOND_PATCH, "sha": "bbb"},
        {"filename": "tests/test_cache.py", "status": "modified", "additions": 3,
         "deletions": 0, "changes": 3,
         "patch": "@@ -1,2 +1,5 @@\n import pytest\n+\n+def test_put():\n+    pass",
         "sha": "ccc"},
        # must be skipped: lockfile
        {"filename": "uv.lock", "status": "modified", "additions": 400,
         "deletions": 200, "changes": 600, "patch": "@@ -1 +1 @@\n-a\n+b", "sha": "ddd"},
        # must be skipped: vendored
        {"filename": "vendor/lib/thing.py", "status": "added", "additions": 10,
         "deletions": 0, "changes": 10, "patch": "@@ -0,0 +1,2 @@\n+x = 1", "sha": "eee"},
        # must be skipped: no patch (binary), caught by the extension glob
        {"filename": "docs/logo.png", "status": "added", "additions": 0,
         "deletions": 0, "changes": 0, "sha": "fff"},
        # must be skipped: a source file the API returned without a patch,
        # which happens when the diff is too large. No glob can catch this.
        {"filename": "app/huge.py", "status": "modified", "additions": 9000,
         "deletions": 8000, "changes": 17000, "sha": "ggg"},
    ]


def pr_meta_payload() -> dict[str, Any]:
    return {
        "title": "Add cache put/get",
        "body": "Adds a put/get pair to Cache.",
        "head": {"sha": "head123"},
        "base": {"sha": "base456"},
        "user": {"login": "someone"},
    }


@pytest.fixture
def tmp_cache(tmp_path: Path) -> DiskCache:
    return DiskCache(tmp_path / "cache")


@pytest.fixture
def github_routes(respx_mock):  # type: ignore[no-untyped-def]
    """Mock both endpoints the fetcher uses, with pagination terminating."""
    base = "https://api.github.com"
    respx_mock.get(f"{base}/repos/dask/dask/pulls/11000").respond(
        200, json=pr_meta_payload())
    respx_mock.get(url__startswith=f"{base}/repos/dask/dask/pulls/11000/files").respond(
        200, json=pr_files_payload())
    return respx_mock


def write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


CACHE_DIFF = """diff --git a/app/cache.py b/app/cache.py
--- a/app/cache.py
+++ b/app/cache.py
@@ -10,3 +10,7 @@ class Cache:
     def __init__(self):
         self._store = {}
 
+    def put(self, key, value):
+        self._lock.acquire()
+        self._store[key] = value
+        self._lock.release()
"""
