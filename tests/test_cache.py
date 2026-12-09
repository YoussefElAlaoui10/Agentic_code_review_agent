"""Cache tests, including the import-time environment-read regression."""

from __future__ import annotations

import json

from reviewer.cache import DiskCache, cache_key, default_cache_dir


class TestCacheKey:
    def test_key_is_independent_of_dict_ordering(self) -> None:
        assert cache_key("ns", {"a": 1, "b": 2}) == cache_key("ns", {"b": 2, "a": 1})

    def test_different_payloads_differ(self) -> None:
        assert cache_key("ns", {"a": 1}) != cache_key("ns", {"a": 2})

    def test_namespace_separates_keys(self) -> None:
        assert cache_key("github", {"a": 1}) != cache_key("llm", {"a": 1})


class TestDiskCache:
    def test_round_trip(self, tmp_path) -> None:
        cache = DiskCache(tmp_path)
        key = cache_key("ns", {"x": 1})
        assert cache.get(key) is None
        cache.set(key, {"ok": True})
        assert cache.get(key) == {"ok": True}
        assert cache.stats() == {"hits": 1, "misses": 1, "writes": 1}

    def test_corrupt_entry_degrades_to_a_miss(self, tmp_path) -> None:
        cache = DiskCache(tmp_path)
        key = cache_key("ns", {"x": 1})
        cache.set(key, {"ok": True})
        cache.path_for(key).write_text("{ not json", encoding="utf-8")
        assert cache.get(key) is None

    def test_disabled_cache_is_a_no_op(self, tmp_path) -> None:
        cache = DiskCache(tmp_path, enabled=False)
        key = cache_key("ns", {"x": 1})
        cache.set(key, {"ok": True})
        assert cache.get(key) is None
        assert not list(tmp_path.rglob("*.json"))

    def test_write_is_atomic_leaving_no_temp_files(self, tmp_path) -> None:
        cache = DiskCache(tmp_path)
        cache.set(cache_key("ns", {"x": 1}), {"ok": True})
        assert not list(tmp_path.rglob("*.tmp"))

    def test_unwritable_directory_does_not_raise(self, tmp_path) -> None:
        blocker = tmp_path / "blocked"
        blocker.write_text("I am a file, not a directory", encoding="utf-8")
        cache = DiskCache(blocker)
        cache.set(cache_key("ns", {"x": 1}), {"ok": True})  # must not raise
        assert cache.get(cache_key("ns", {"x": 1})) is None


class TestDefaultCacheDir:
    def test_environment_is_read_when_called_not_at_import(self, monkeypatch,
                                                           tmp_path) -> None:
        """Regression: REVIEWER_CACHE_DIR was read once at import time.

        Anything setting it afterwards was ignored, so the test suite wrote into
        the developer's real cache and read stale entries back -- one test cached
        a 200 for a pull request and a later test expecting a 404 saw the 200.
        """
        monkeypatch.setenv("REVIEWER_CACHE_DIR", str(tmp_path / "set-later"))
        assert default_cache_dir() == tmp_path / "set-later"

    def test_falls_back_when_unset(self, monkeypatch) -> None:
        monkeypatch.delenv("REVIEWER_CACHE_DIR", raising=False)
        assert default_cache_dir().name == "reviewer"

    def test_cache_without_a_directory_uses_the_resolved_default(self, monkeypatch,
                                                                 tmp_path) -> None:
        monkeypatch.setenv("REVIEWER_CACHE_DIR", str(tmp_path / "chosen"))
        cache = DiskCache()
        cache.set(cache_key("ns", {"x": 1}), {"ok": True})
        assert (tmp_path / "chosen").exists()
        assert json.loads(
            next((tmp_path / "chosen").rglob("*.json")).read_text()) == {"ok": True}
