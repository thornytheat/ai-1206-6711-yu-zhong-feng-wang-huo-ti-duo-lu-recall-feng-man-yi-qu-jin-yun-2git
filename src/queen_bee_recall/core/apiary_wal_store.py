"""SQLite WAL store, atomic JSON export, iterative cycle check, and config-hash cache hub."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence


class QueenRecallError(Exception):
    """Base structured domain exception for queen_bee_recall."""

    http_status: int = 400

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


class ApiaryValidationError(QueenRecallError):
    """Raised when breeder recall requests or policy payloads are malformed."""

    http_status = 400


class ApiaryPolicyError(QueenRecallError):
    """Raised on stale optimistic-lock version or overlapping rule windows."""

    http_status = 409


class ApiaryPersistenceError(QueenRecallError):
    """Raised when SQLite WAL or atomic JSON persistence paths cannot be written."""

    http_status = 500


class ApiaryOodRejectionError(QueenRecallError):
    """Raised when a query fails Helmholtz free-energy or vocabulary OOD checks."""

    http_status = 422


class ApiaryCycleError(QueenRecallError):
    """Raised when a policy or module dependency graph contains a cycle."""

    http_status = 400


def default_config_dir() -> Path:
    env_dir = os.environ.get("QBR_CONFIG_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[3] / "configs"


def default_db_path() -> Path:
    env_db = os.environ.get("QBR_DB_PATH")
    if env_db:
        return Path(env_db)
    return Path(__file__).resolve().parents[3] / "data" / "queen_bee_recall.sqlite3"


def load_json_file(path: str | Path) -> Any:
    file_path = Path(path)
    try:
        raw = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ApiaryPersistenceError(
            "QBR_CONFIG_READ_FAILED",
            f"Unable to read JSON file: {file_path}",
            {"path": str(file_path), "reason": str(exc)},
        ) from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ApiaryValidationError(
            "QBR_JSON_PARSE_FAILED",
            f"Invalid JSON syntax in {file_path}",
            {"path": str(file_path), "line": exc.lineno, "col": exc.colno},
        ) from exc


def parse_utc_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ApiaryValidationError(
            "QBR_INVALID_TIMESTAMP",
            "Timestamp must be a non-empty ISO-8601 string",
            {"value": value},
        )
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ApiaryValidationError(
            "QBR_INVALID_TIMESTAMP",
            f"Malformed ISO-8601 timestamp: {value}",
            {"value": value},
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def compute_config_hash(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def detect_dependency_cycles(graph: Mapping[str, Sequence[str]]) -> list[list[str]]:
    """Non-recursive Tarjan SCC cycle detection supporting self-loops and deep graphs."""
    all_nodes: list[str] = list(dict.fromkeys([*graph.keys(), *[n for nbrs in graph.values() for n in nbrs]]))
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    scc_stack: list[str] = []
    cycles: list[list[str]] = []

    for start in all_nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        scc_stack.append(start)
        on_stack.add(start)

        while call_stack:
            node, edge_idx = call_stack[-1]
            neighbors = list(graph.get(node, ()))
            if edge_idx < len(neighbors):
                call_stack[-1] = (node, edge_idx + 1)
                nxt = neighbors[edge_idx]
                if nxt not in indices:
                    indices[nxt] = index_counter
                    lowlink[nxt] = index_counter
                    index_counter += 1
                    scc_stack.append(nxt)
                    on_stack.add(nxt)
                    call_stack.append((nxt, 0))
                elif nxt in on_stack:
                    lowlink[node] = min(lowlink[node], indices[nxt])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == indices[node]:
                    component: list[str] = []
                    while True:
                        member = scc_stack.pop()
                        on_stack.remove(member)
                        component.append(member)
                        if member == node:
                            break
                    component.reverse()
                    if len(component) > 1 or (len(component) == 1 and component[0] in graph.get(component[0], ())):
                        cycles.append(component)
    return cycles


def assert_acyclic_graph(graph: Mapping[str, Sequence[str]]) -> None:
    cycles = detect_dependency_cycles(graph)
    if cycles:
        raise ApiaryCycleError(
            "QBR_CYCLE_DEPENDENCY",
            "Cyclic dependency detected in module/policy graph",
            {"cycles": cycles},
        )


def atomic_write_json(target_path: str | Path, payload: Mapping[str, Any] | Sequence[Any]) -> Path:
    dest = Path(target_path)
    tmp_path: Path | None = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        return dest
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise ApiaryPersistenceError(
            "QBR_PERSISTENCE_READONLY",
            f"Atomic JSON export failed for path: {dest}",
            {"path": str(dest), "reason": str(exc)},
        ) from exc


class PolicyInvalidationRegistry:
    """Thread-safe cross-module cache hub keyed by canonical policy config_hash."""

    def __init__(self, initial_hash: str = "bootstrap-uninitialized") -> None:
        self._lock = threading.RLock()
        self._active_hash = initial_hash
        self._generation = 0
        self._caches: dict[str, dict[str, Any]] = {}
        self._callbacks: dict[str, Callable[[str], None]] = {}
        self._invalidation_counts: dict[str, int] = {}

    @property
    def active_hash(self) -> str:
        with self._lock:
            return self._active_hash

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def register_module(self, module_name: str, on_invalidate: Callable[[str], None] | None = None) -> None:
        with self._lock:
            self._caches.setdefault(module_name, {})
            self._invalidation_counts.setdefault(module_name, 0)
            if on_invalidate is not None:
                self._callbacks[module_name] = on_invalidate

    def cache_get(self, module_name: str, key: str) -> Any | None:
        with self._lock:
            bucket = self._caches.setdefault(module_name, {})
            scoped_key = f"{self._active_hash}:{key}"
            return bucket.get(scoped_key)

    def cache_set(self, module_name: str, key: str, value: Any) -> None:
        with self._lock:
            bucket = self._caches.setdefault(module_name, {})
            scoped_key = f"{self._active_hash}:{key}"
            bucket[scoped_key] = value

    def invalidate_module(self, module_name: str) -> None:
        with self._lock:
            bucket = self._caches.get(module_name)
            if bucket is not None:
                bucket.clear()

    def publish_hash(self, new_hash: str) -> dict[str, Any]:
        with self._lock:
            previous_hash = self._active_hash
            changed = new_hash != previous_hash
            self._active_hash = new_hash
            self._generation += 1
            cleared: list[str] = []
            if changed:
                for mod_name, bucket in self._caches.items():
                    bucket.clear()
                    self._invalidation_counts[mod_name] = self._invalidation_counts.get(mod_name, 0) + 1
                    cleared.append(mod_name)
                    cb = self._callbacks.get(mod_name)
                    if cb is not None:
                        cb(new_hash)
            return {
                "previous_hash": previous_hash,
                "active_config_hash": self._active_hash,
                "generation": self._generation,
                "changed": changed,
                "cleared_modules": sorted(cleared),
            }

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_config_hash": self._active_hash,
                "generation": self._generation,
                "registered_modules": sorted(self._caches.keys()),
                "invalidation_counts": dict(self._invalidation_counts),
                "bucket_sizes": {k: len(v) for k, v in self._caches.items()},
            }


class ApiaryWalStore:
    """SQLite WAL connection manager with BEGIN IMMEDIATE locking and read-only guard."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._init_lock = threading.RLock()

    def connect(self) -> sqlite3.Connection:
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except (OSError, sqlite3.Error) as exc:
            raise ApiaryPersistenceError(
                "QBR_PERSISTENCE_READONLY",
                f"SQLite WAL store cannot open writable database at {self.db_path}",
                {"db_path": str(self.db_path), "reason": str(exc)},
            ) from exc

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        with self._init_lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except QueenRecallError:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            except (OSError, sqlite3.Error) as exc:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise ApiaryPersistenceError(
                    "QBR_PERSISTENCE_WRITE_FAILED",
                    f"SQLite WAL transaction failed at {self.db_path}",
                    {"db_path": str(self.db_path), "reason": str(exc)},
                ) from exc
            finally:
                conn.close()
