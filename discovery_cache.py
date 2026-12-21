"""Small stdlib disk JSON TTL cache for discovery lookups.

One file per key lives under ``directory``.  File names are SHA-256 hashes of
the key (the key itself is never stored), writes are atomic (temporary file +
``os.replace``), corrupt or expired entries are treated as missing, and the
number of live entries is bounded by ``max_entries``.

The cache is plain UTF-8 JSON on disk: never put API keys, SMTP passwords or
other secrets in keys or values.  ``make_key`` leaves out credential-like
keyword arguments (``api_key``, ``token``, ``password``, ``mailto``, ...) so
the usual query fields are safe to pass.

Typical use::

    cache = DiscoveryCache(Path(state_dir) / "discovery-cache")
    key = cache.make_key(
        "openalex.search", query=query, title=title, author=author,
        limit=limit, page=page,
    )
    rows = cache.get(key)
    if rows is None:
        rows = paper_search.search(...)
        cache.set(key, rows)

A cache is best-effort: ``get`` returns None for missing, expired, corrupt or
unreadable entries and ``set`` returns False instead of raising when the disk
write fails, so discovery keeps working when the cache does not.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

__all__ = ["DiscoveryCache", "make_key"]

DEFAULT_TTL = 3600.0
DEFAULT_MAX_ENTRIES = 256
DEFAULT_DIRECTORY = (
    Path(__file__).resolve().parent / ".swarmholler" / "discovery-cache"
)
ENV_DIRECTORY = "SWARMHOLLER_DISCOVERY_CACHE_DIR"
ENV_TTL = "SWARMHOLLER_DISCOVERY_CACHE_TTL"
ENV_MAX_ENTRIES = "SWARMHOLLER_DISCOVERY_CACHE_MAX_ENTRIES"

_FORMAT_VERSION = 1
_ENTRY_NAME = re.compile(r"^[0-9a-f]{64}\.json$")
_TEMP_PREFIX = ".tmp-"
_SECRET_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "key",
        "access_key",
        "access_token",
        "authorization",
        "contact",
        "contact_email",
        "cookie",
        "credential",
        "credentials",
        "e_mail",
        "email",
        "mailto",
        "password",
        "passwd",
        "secret",
        "token",
    }
)
_SECRET_SUFFIXES = (
    "_api_key",
    "_authorization",
    "_contact",
    "_cookie",
    "_credential",
    "_credentials",
    "_email",
    "_key",
    "_passwd",
    "_password",
    "_secret",
    "_token",
)


def _sensitive_name(name):
    """Return True when a keyword argument name looks like a secret/contact."""
    key = str(name).strip().lower().replace("-", "_")
    return key in _SECRET_NAMES or key.endswith(_SECRET_SUFFIXES)


def make_key(namespace, *parts, **params):
    """Return a stable string cache key for a discovery query.

    ``namespace`` names the operation (for example ``"openalex.search"``),
    ``parts`` are positional values, and ``params`` are named query fields.
    Keyword arguments whose names look like credentials or contact details
    (``api_key``, ``token``, ``password``, ``mailto``, ``email``, ...) are
    deliberately omitted so changing an API key does not fragment the cache.
    Do not pass secrets positionally.

    Raises ValueError for an empty namespace, non-JSON values, or NaN/Infinity.
    """
    if not isinstance(namespace, str) or not namespace.strip():
        raise ValueError("namespace must be a non-empty string")
    clean = {
        str(name): value
        for name, value in params.items()
        if not _sensitive_name(name)
    }
    payload = {"namespace": namespace.strip(), "parts": list(parts), "params": clean}
    try:
        return json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("cache key values must be JSON serializable") from exc


def _reject_constant(value):
    raise ValueError("invalid JSON constant: " + str(value))


def _ttl_value(ttl):
    if isinstance(ttl, bool):
        raise ValueError("ttl must be a non-negative number of seconds")
    try:
        value = float(ttl)
    except (TypeError, ValueError) as exc:
        raise ValueError("ttl must be a non-negative number of seconds") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError("ttl must be a non-negative number of seconds")
    return value


def _max_entries_value(max_entries):
    message = "max_entries must be a non-negative integer"
    if isinstance(max_entries, bool):
        raise ValueError(message)
    try:
        value = int(max_entries)
    except (TypeError, ValueError) as exc:
        raise ValueError(message) from exc
    if isinstance(max_entries, float) and max_entries != value:
        raise ValueError(message)
    if value < 0:
        raise ValueError(message)
    return value


def _env_ttl(env):
    raw = str(env.get(ENV_TTL, "") or "").strip()
    if not raw:
        return DEFAULT_TTL
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TTL
    return value if math.isfinite(value) and value >= 0 else DEFAULT_TTL


def _env_max_entries(env):
    raw = str(env.get(ENV_MAX_ENTRIES, "") or "").strip()
    if not raw:
        return DEFAULT_MAX_ENTRIES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_ENTRIES
    return value if value >= 0 else DEFAULT_MAX_ENTRIES


class DiscoveryCache:
    """A tiny per-key JSON file cache with TTL and a bounded entry count."""

    def __init__(
        self,
        directory,
        ttl=DEFAULT_TTL,
        max_entries=DEFAULT_MAX_ENTRIES,
        *,
        clock=None,
    ):
        if directory is None or (
            isinstance(directory, (str, bytes)) and not str(directory).strip()
        ):
            raise ValueError("directory must be a non-empty path")
        try:
            self.directory = Path(os.fspath(directory)).expanduser()
        except TypeError as exc:
            raise ValueError("directory must be a non-empty path") from exc
        self.ttl = _ttl_value(ttl)
        self.max_entries = _max_entries_value(max_entries)
        self._clock = clock if clock is not None else time.time
        if not callable(self._clock):
            raise ValueError("clock must be callable")
        try:
            if self.directory.exists() and not self.directory.is_dir():
                raise ValueError("cache directory is not a directory")
        except OSError:
            pass

    @classmethod
    def from_env(cls, directory=None, *, env=None):
        """Build a cache from ``SWARMHOLLER_DISCOVERY_CACHE_*`` environment vars.

        ``SWARMHOLLER_DISCOVERY_CACHE_DIR`` overrides the default directory
        (an explicit ``directory`` argument takes precedence over the env var).
        ``SWARMHOLLER_DISCOVERY_CACHE_TTL`` defaults to 3600 seconds and
        ``SWARMHOLLER_DISCOVERY_CACHE_MAX_ENTRIES`` to 256; a value of 0
        disables caching, and malformed or out-of-range values fall back to
        the defaults.
        """
        source = os.environ if env is None else env
        if directory is None:
            raw = str(source.get(ENV_DIRECTORY, "") or "").strip()
            directory = raw or DEFAULT_DIRECTORY
        return cls(
            directory,
            ttl=_env_ttl(source),
            max_entries=_env_max_entries(source),
        )

    @property
    def enabled(self):
        """False when ttl == 0 or max_entries == 0."""
        return self.ttl > 0 and self.max_entries > 0

    @staticmethod
    def check_key(key):
        """Return a validated cache key string."""
        if not isinstance(key, str) or not key.strip():
            raise ValueError("cache key must be a non-empty string")
        return key

    def path_for(self, key):
        """Return the hashed entry path for ``key`` (never the key itself)."""
        key = self.check_key(key)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / (digest + ".json")

    def make_key(self, namespace, *parts, **params):
        """Convenience wrapper for module-level :func:`make_key`."""
        return make_key(namespace, *parts, **params)

    def _read_entry(self, path):
        """Return a validated entry dict, or None when missing/corrupt."""
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        try:
            entry = json.loads(raw, parse_constant=_reject_constant)
        except (TypeError, ValueError):
            return None
        if not isinstance(entry, dict) or entry.get("version") != _FORMAT_VERSION:
            return None
        if "value" not in entry:
            return None
        for field in ("stored_at", "expires_at"):
            value = entry.get(field)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                return None
        return entry

    @staticmethod
    def _unlink(path):
        try:
            path.unlink()
        except OSError:
            return False
        return True

    def get(self, key):
        """Return the cached value for ``key``, or None if absent/expired/corrupt.

        Expired and corrupt entry files are removed on a best-effort basis.
        JSON ``null`` and a missing key both read back as None.
        """
        key = self.check_key(key)
        if not self.enabled:
            return None
        path = self.path_for(key)
        entry = self._read_entry(path)
        if entry is None:
            self._unlink(path)
            return None
        if entry["expires_at"] <= self._clock():
            self._unlink(path)
            return None
        return entry["value"]

    def set(self, key, value):
        """Atomically store a JSON-serializable value; return True on success.

        Returns False when caching is disabled or the disk write fails (the
        cache is best-effort).  Raises ValueError when the key is invalid or
        the value cannot be encoded as strict JSON (for example NaN).
        """
        key = self.check_key(key)
        if not self.enabled:
            return False
        now = self._clock()
        entry = {
            "version": _FORMAT_VERSION,
            "stored_at": now,
            "expires_at": now + self.ttl,
            "value": value,
        }
        try:
            payload = json.dumps(
                entry,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("cache value must be JSON serializable") from exc
        path = self.path_for(key)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        tmp_name = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=_TEMP_PREFIX, suffix=".json", dir=str(self.directory)
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(tmp_name, path)
            tmp_name = None
        except (OSError, UnicodeError):
            return False
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        self.prune()
        return True

    def delete(self, key):
        """Remove one entry; return True when a file was removed."""
        return self._unlink(self.path_for(self.check_key(key)))

    def clear(self):
        """Remove all cached entries (and leftover temp files); return the count.

        Only cache entry files and our temp files are touched; foreign files
        in the directory are left alone.
        """
        try:
            paths = list(self.directory.iterdir())
        except OSError:
            return 0
        removed = 0
        for path in paths:
            ours = _ENTRY_NAME.fullmatch(path.name) or path.name.startswith(
                _TEMP_PREFIX
            )
            if ours and self._unlink(path):
                removed += 1
        return removed

    def prune(self):
        """Drop expired/corrupt entries and the oldest beyond ``max_entries``.

        Returns the number of entry files removed.  Filesystem errors are
        ignored (best-effort).  Foreign files are never touched.
        """
        if not self.enabled:
            return 0
        now = self._clock()
        try:
            paths = list(self.directory.iterdir())
        except OSError:
            return 0
        removed = 0
        live = []
        for path in paths:
            if not _ENTRY_NAME.fullmatch(path.name):
                continue
            entry = self._read_entry(path)
            if entry is None or entry["expires_at"] <= now:
                if self._unlink(path):
                    removed += 1
                continue
            live.append((entry["stored_at"], entry["expires_at"], path.name, path))
        if len(live) > self.max_entries:
            live.sort(key=lambda item: (item[0], item[1], item[2]))
            for _, _, _, path in live[: len(live) - self.max_entries]:
                if self._unlink(path):
                    removed += 1
        return removed

    def __len__(self):
        """Return the number of live (unexpired, readable) entries."""
        if not self.enabled:
            return 0
        now = self._clock()
        try:
            paths = list(self.directory.iterdir())
        except OSError:
            return 0
        count = 0
        for path in paths:
            if not _ENTRY_NAME.fullmatch(path.name):
                continue
            entry = self._read_entry(path)
            if entry is not None and entry["expires_at"] > now:
                count += 1
        return count
