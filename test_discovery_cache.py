import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import discovery_cache
from discovery_cache import DiscoveryCache, make_key


class Clock:
    def __init__(self, value=1000.0):
        self.now = value

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        return self.now


class DiscoveryCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "discovery-cache"
        self.clock = Clock()

    def cache(self, **kwargs):
        kwargs.setdefault("clock", self.clock)
        return DiscoveryCache(self.directory, **kwargs)

    def entry_files(self):
        if not self.directory.exists():
            return []
        return sorted(
            path.name
            for path in self.directory.iterdir()
            if path.is_file() and not path.name.startswith(".tmp-")
        )

    def test_roundtrip_persists_across_instances(self):
        cache = self.cache()
        self.assertFalse(self.directory.exists())
        value = {
            "rows": [{"title": "A paper", "year": 2024, "pdf_urls": []}],
            "total": 1,
            "note": "unicode: café",
        }
        self.assertTrue(cache.set("k", value))
        self.assertEqual(cache.get("k"), value)
        # A fresh object reads the JSON file written by the first one.
        self.assertEqual(self.cache().get("k"), value)
        # JSON null/false/zero/empty-list values are preserved, not confused
        # with a missing key.
        for key, stored in (
            ("empty-list", []),
            ("false", False),
            ("zero", 0),
            ("empty-string", ""),
            ("none", None),
        ):
            self.assertTrue(cache.set(key, stored))
            self.assertEqual(cache.get(key), stored)
        # Mutating a returned value cannot change the stored JSON.
        fetched = cache.get("k")
        fetched["rows"].append("mutated")
        self.assertEqual(cache.get("k"), value)

    def test_missing_and_invalid_keys(self):
        cache = self.cache()
        self.assertIsNone(cache.get("missing"))
        self.assertFalse(cache.delete("missing"))
        for bad in ("", "   ", None, 42, ["k"]):
            with self.subTest(key=bad):
                with self.assertRaises(ValueError):
                    cache.get(bad)
                with self.assertRaises(ValueError):
                    cache.set(bad, 1)
                with self.assertRaises(ValueError):
                    cache.path_for(bad)
                with self.assertRaises(ValueError):
                    cache.delete(bad)
        with self.assertRaises(ValueError):
            cache.set("bad-value", object())
        with self.assertRaises(ValueError):
            cache.set("nan", float("nan"))
        with self.assertRaises(ValueError):
            cache.set("inf", float("inf"))
        self.assertIsNone(cache.get("bad-value"))
        self.assertEqual(self.entry_files(), [])

    def test_ttl_expiry_and_boundary_with_injected_clock(self):
        cache = self.cache(ttl=10)
        self.assertTrue(cache.set("k", {"x": 1}))
        path = cache.path_for("k")
        self.assertTrue(path.exists())
        self.clock.advance(9.999)
        self.assertEqual(cache.get("k"), {"x": 1})
        self.assertTrue(path.exists())
        self.clock.advance(0.001)  # exactly at expires_at -> expired
        self.assertIsNone(cache.get("k"))
        self.assertFalse(path.exists())
        self.assertEqual(len(cache), 0)

    def test_corrupt_and_wrong_shape_entries_are_ignored(self):
        cache = self.cache()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = cache.path_for("k")
        bad_entries = [
            b"not json at all",
            b"\xff\xfe\x00",
            b"[]",
            b'"a string"',
            json.dumps({"version": 1, "stored_at": 1, "expires_at": 2}).encode(),
            json.dumps({"version": 1, "stored_at": 1, "expires_at": "soon", "value": 1}).encode(),
            json.dumps({"version": 1, "stored_at": "x", "expires_at": 9999999999, "value": 1}).encode(),
            json.dumps({"version": 2, "stored_at": 1, "expires_at": 9999999999, "value": 1}).encode(),
            b'{"version":1,"stored_at":1,"expires_at":9999999999,"value":NaN}',
        ]
        for raw in bad_entries:
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertIsNone(cache.get("k"))
                self.assertFalse(path.exists())
        # A corrupt entry for one key must not hide a healthy entry.
        self.assertTrue(cache.set("good", [1, 2, 3]))
        path.write_text("{broken", encoding="utf-8")
        self.assertIsNone(cache.get("k"))
        self.assertEqual(cache.get("good"), [1, 2, 3])

    def test_set_is_atomic_and_cleans_up_temp_files(self):
        cache = self.cache()
        self.assertTrue(cache.set("k", "old"))
        path = cache.path_for("k")
        before = path.read_bytes()
        temp_seen = []

        def failing_replace(src, dst):
            temp_seen.append(Path(src))
            self.assertTrue(Path(src).exists())
            self.assertEqual(Path(dst), path)
            raise OSError("disk full")

        with patch.object(discovery_cache.os, "replace", side_effect=failing_replace):
            self.assertFalse(cache.set("k", "new"))
        self.assertEqual(len(temp_seen), 1)
        self.assertEqual(temp_seen[0].parent, self.directory)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(cache.get("k"), "old")
        self.assertEqual(
            sorted(p.name for p in self.directory.iterdir()), [path.name]
        )

        # A successful overwrite leaves exactly one entry and no temp files.
        self.assertTrue(cache.set("k", "new"))
        self.assertEqual(cache.get("k"), "new")
        self.assertEqual(
            sorted(p.name for p in self.directory.iterdir()), [path.name]
        )

    def test_write_failure_is_best_effort(self):
        cache = self.cache()
        self.assertTrue(cache.set("k", "old"))
        with patch.object(
            discovery_cache.tempfile, "mkstemp", side_effect=OSError("no space")
        ):
            self.assertFalse(cache.set("k", "new"))
        self.assertEqual(cache.get("k"), "old")
        self.assertEqual(
            [p.name for p in self.directory.iterdir()], [cache.path_for("k").name]
        )

        # A directory path that cannot be created (a file is in the way) must
        # make the cache a no-op rather than raise.
        blocked = self.root / "plain-file"
        blocked.write_text("x", encoding="utf-8")
        broken = DiscoveryCache(blocked / "cache", clock=self.clock)
        self.assertFalse(broken.set("k", 1))
        self.assertIsNone(broken.get("k"))

    def test_max_entries_prunes_oldest(self):
        cache = self.cache(ttl=1000, max_entries=3)
        for index in range(5):
            self.clock.advance(1)
            self.assertTrue(cache.set(f"k{index}", index))
        self.assertEqual(len(cache), 3)
        self.assertEqual(len(self.entry_files()), 3)
        for index in (0, 1):
            self.assertIsNone(cache.get(f"k{index}"))
        for index in (2, 3, 4):
            self.assertEqual(cache.get(f"k{index}"), index)
        # Rewriting an existing key does not grow the cache.
        self.assertTrue(cache.set("k4", 44))
        self.assertEqual(len(cache), 3)
        self.assertEqual(len(self.entry_files()), 3)
        self.assertEqual(cache.get("k4"), 44)

    def test_prune_removes_expired_and_corrupt_but_not_foreign_files(self):
        cache = self.cache(ttl=5)
        self.assertTrue(cache.set("a", 1))  # t=1000, expires 1005
        self.clock.advance(8)
        # Setting b also auto-prunes the expired a entry.
        self.assertTrue(cache.set("b", 2))  # t=1008, expires 1013
        self.assertFalse(cache.path_for("a").exists())
        self.clock.advance(2)
        self.assertTrue(cache.set("c", 3))  # t=1010, expires 1015
        corrupt = cache.path_for("corrupt")
        corrupt.write_text("{oops", encoding="utf-8")
        foreign = self.directory / "notes.txt"
        foreign.write_text("keep me", encoding="utf-8")

        self.clock.advance(4)  # t=1014: b expired, c still live
        removed = cache.prune()
        self.assertEqual(removed, 2)
        self.assertFalse(cache.path_for("a").exists())
        self.assertFalse(cache.path_for("b").exists())
        self.assertFalse(corrupt.exists())
        self.assertTrue(cache.path_for("c").exists())
        self.assertEqual(foreign.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(cache.get("c"), 3)

    def test_clear_only_removes_cache_files(self):
        cache = self.cache()
        self.assertTrue(cache.set("a", 1))
        self.assertTrue(cache.set("b", 2))
        foreign = self.directory / "notes.txt"
        foreign.write_text("keep me", encoding="utf-8")
        leftover_temp = self.directory / ".tmp-leftover.json"
        leftover_temp.write_text("{}", encoding="utf-8")
        removed = cache.clear()
        self.assertEqual(removed, 3)
        self.assertIsNone(cache.get("a"))
        self.assertIsNone(cache.get("b"))
        self.assertEqual(foreign.read_text(encoding="utf-8"), "keep me")
        self.assertFalse(leftover_temp.exists())
        self.assertEqual(cache.clear(), 0)
        # Clearing a directory that does not exist is harmless.
        self.assertEqual(DiscoveryCache(self.root / "nowhere").clear(), 0)

    def test_disabled_cache_is_a_noop(self):
        for kwargs in ({"ttl": 0}, {"max_entries": 0}):
            with self.subTest(kwargs=kwargs):
                cache = self.cache(**kwargs)
                self.assertFalse(cache.enabled)
                self.assertFalse(cache.set("k", 1))
                self.assertIsNone(cache.get("k"))
                self.assertEqual(len(cache), 0)
                self.assertEqual(cache.prune(), 0)
                self.assertFalse(cache.delete("k"))
        self.assertFalse(self.directory.exists())

    def test_constructor_validation(self):
        for bad in (None, "", "   ", object()):
            with self.subTest(directory=bad):
                with self.assertRaises(ValueError):
                    DiscoveryCache(bad)
        plain = self.root / "not-a-dir"
        plain.write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            DiscoveryCache(plain)
        for bad in (-1, "slow", None, True, float("nan"), float("inf")):
            with self.subTest(ttl=bad):
                with self.assertRaises(ValueError):
                    DiscoveryCache(self.directory, ttl=bad)
        for bad in (-1, "many", None, True, 2.5):
            with self.subTest(max_entries=bad):
                with self.assertRaises(ValueError):
                    DiscoveryCache(self.directory, max_entries=bad)
        with self.assertRaises(ValueError):
            DiscoveryCache(self.directory, clock=42)
        # Numeric strings are accepted by the constructor.
        cache = DiscoveryCache(self.directory, ttl="30", max_entries="4")
        self.assertEqual(cache.ttl, 30.0)
        self.assertEqual(cache.max_entries, 4)

    def test_get_and_prune_on_missing_directory(self):
        cache = DiscoveryCache(self.directory, clock=self.clock)
        self.assertIsNone(cache.get("k"))
        self.assertEqual(cache.prune(), 0)
        self.assertEqual(len(cache), 0)

    def test_make_key_is_stable_and_omits_secret_like_fields(self):
        first = make_key(
            "openalex.search",
            query="open access",
            title="The state of OA",
            author="Piwowar",
            limit=10,
            page=2,
        )
        second = make_key(
            "openalex.search",
            page=2,
            limit=10,
            author="Piwowar",
            title="The state of OA",
            query="open access",
        )
        self.assertEqual(first, second)
        self.assertNotEqual(first, make_key("openalex.search", query="open access", page=3))
        self.assertNotEqual(first, make_key("crossref.search", query="open access", page=2))

        with_secrets = make_key(
            "openalex.lookup",
            doi="10.21105/joss.00024",
            mailto="reader@example.org",
            email="reader@example.org",
            api_key="SUPER-SECRET-KEY",
            token="tok-123",
            password="hunter2",
        )
        without_secrets = make_key("openalex.lookup", doi="10.21105/joss.00024")
        self.assertEqual(with_secrets, without_secrets)
        self.assertNotIn("SUPER-SECRET-KEY", with_secrets)
        self.assertNotIn("reader@example.org", with_secrets)
        self.assertNotIn("hunter2", with_secrets)
        # "author" is query data, not a credential: it must be preserved.
        self.assertIn("Piwowar", make_key("openalex.search", author="Piwowar"))

        for bad_namespace in ("", "   ", None, 42):
            with self.subTest(namespace=bad_namespace):
                with self.assertRaises(ValueError):
                    make_key(bad_namespace, query="x")
        with self.assertRaises(ValueError):
            make_key("openalex.search", query=object())
        with self.assertRaises(ValueError):
            make_key("openalex.search", page=float("nan"))

        cache = self.cache()
        self.assertEqual(cache.make_key("x", a=1), make_key("x", a=1))

    def test_key_is_not_written_to_disk(self):
        cache = self.cache()
        key = "sensitive-query-text-xyz"
        self.assertTrue(cache.set(key, {"title": "Public metadata"}))
        path = cache.path_for(key)
        self.assertEqual(
            path.name, hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json"
        )
        self.assertNotIn(key, path.name)
        content = path.read_text(encoding="utf-8")
        self.assertNotIn(key, content)
        self.assertEqual(json.loads(content)["value"], {"title": "Public metadata"})

    def test_from_env(self):
        default = DiscoveryCache.from_env(self.directory, env={})
        self.assertEqual(default.directory, self.directory)
        self.assertEqual(default.ttl, 3600.0)
        self.assertEqual(default.max_entries, 256)

        env = {
            discovery_cache.ENV_DIRECTORY: str(self.directory),
            discovery_cache.ENV_TTL: "25",
            discovery_cache.ENV_MAX_ENTRIES: "2",
        }
        cache = DiscoveryCache.from_env(env=env)
        self.assertEqual(cache.directory, self.directory)
        self.assertEqual(cache.ttl, 25.0)
        self.assertEqual(cache.max_entries, 2)
        for index in range(3):
            self.clock.advance(1)
            self.assertTrue(cache.set(f"k{index}", index))
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.get("k0"))

        explicit = DiscoveryCache.from_env(
            self.root / "explicit", env={discovery_cache.ENV_DIRECTORY: "/ignored/path"}
        )
        self.assertEqual(explicit.directory, self.root / "explicit")

        disabled = DiscoveryCache.from_env(
            env={discovery_cache.ENV_TTL: "0", discovery_cache.ENV_MAX_ENTRIES: "0"}
        )
        self.assertFalse(disabled.enabled)

        for bad_ttl in ("nope", "-1", "nan", "inf"):
            with self.subTest(ttl=bad_ttl):
                cache = DiscoveryCache.from_env(
                    self.directory, env={discovery_cache.ENV_TTL: bad_ttl}
                )
                self.assertEqual(cache.ttl, 3600.0)
        for bad_max in ("nope", "-1", "2.5"):
            with self.subTest(max_entries=bad_max):
                cache = DiscoveryCache.from_env(
                    self.directory, env={discovery_cache.ENV_MAX_ENTRIES: bad_max}
                )
                self.assertEqual(cache.max_entries, 256)

    def test_clock_is_used_for_stored_and_expiry_timestamps(self):
        self.clock.now = 1234.5
        cache = self.cache(ttl=60)
        self.assertTrue(cache.set("k", 1))
        entry = json.loads(cache.path_for("k").read_text(encoding="utf-8"))
        self.assertEqual(entry["stored_at"], 1234.5)
        self.assertEqual(entry["expires_at"], 1294.5)
        self.assertEqual(entry["version"], 1)


if __name__ == "__main__":
    unittest.main()
