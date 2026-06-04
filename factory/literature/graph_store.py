"""SQLite cache for OpenAlex works, citation edges, and traversal runs."""

from __future__ import annotations

import datetime
import hashlib
import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from factory.literature.client import OpenAlexWork
from factory.literature.errors import GraphStoreCorruption

JsonScalar = str | int | float | bool | None


@dataclass(frozen=True, slots=True)
class TraversalRunRecord:
    """Stored traversal-run metadata from the graph cache."""

    run_id: str
    seed_work_ids: tuple[str, ...]
    policy: dict[str, JsonScalar]
    started_at: str
    completed_at: str | None
    visited_count: int
    accepted_count: int


@dataclass(frozen=True, slots=True)
class GraphEdgeRecord:
    """Stored edge for one traversal run."""

    source_work_id: str
    target_work_id: str
    edge_kind: str


def _normalize_schema_sql(sql: str) -> str:
    compact = " ".join(sql.strip().split()).lower()
    return compact.replace("create table if not exists ", "create table ")


_SCHEMA_SQL = {
    "meta": "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "works": """
        CREATE TABLE IF NOT EXISTS works (
            work_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            cached_at TEXT NOT NULL
        )
    """,
    "edges": """
        CREATE TABLE IF NOT EXISTS edges (
            source_work_id TEXT NOT NULL,
            target_work_id TEXT NOT NULL,
            edge_kind TEXT NOT NULL CHECK (edge_kind IN ('backward','forward','related')),
            traversal_run_id TEXT NOT NULL,
            PRIMARY KEY (source_work_id, target_work_id, edge_kind, traversal_run_id)
        )
    """,
    "traversal_runs": """
        CREATE TABLE IF NOT EXISTS traversal_runs (
            run_id TEXT PRIMARY KEY,
            seed_ids_json TEXT NOT NULL,
            policy_json TEXT NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            visited_count INTEGER NOT NULL,
            accepted_count INTEGER NOT NULL
        )
    """,
    "ranking_scores": """
        CREATE TABLE IF NOT EXISTS ranking_scores (
            run_id TEXT NOT NULL,
            work_id TEXT NOT NULL,
            score REAL NOT NULL,
            rank INTEGER NOT NULL,
            PRIMARY KEY (run_id, work_id)
        )
    """,
}

_EXPECTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "meta": ("key", "value"),
    "works": ("work_id", "payload_json", "payload_sha256", "cached_at"),
    "edges": ("source_work_id", "target_work_id", "edge_kind", "traversal_run_id"),
    "traversal_runs": (
        "run_id",
        "seed_ids_json",
        "policy_json",
        "started_at",
        "completed_at",
        "visited_count",
        "accepted_count",
    ),
    "ranking_scores": ("run_id", "work_id", "score", "rank"),
}
_SCHEMA_HASH = hashlib.sha256(
    json.dumps(
        {table: _normalize_schema_sql(sql) for table, sql in _SCHEMA_SQL.items()},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
).hexdigest()


class OpenAlexGraphStore:
    """Local OpenAlex graph cache kept separate from EvidenceLedger."""

    def __init__(self, db_path: Path, *, rebuild: bool = False) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if rebuild and self.db_path.exists():
            self.db_path.unlink()
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._bootstrap()

    def close(self) -> None:
        self._conn.close()

    def _bootstrap(self) -> None:
        cursor = self._conn.cursor()
        for schema_sql in _SCHEMA_SQL.values():
            cursor.execute(schema_sql)
        cursor.execute("SELECT value FROM meta WHERE key = 'schema_hash'")
        row = cursor.fetchone()
        if row is None:
            cursor.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_hash', ?)",
                (_SCHEMA_HASH,),
            )
        elif row["value"] != _SCHEMA_HASH:
            raise GraphStoreCorruption(
                f"OpenAlexGraphStore schema hash mismatch at {self.db_path}"
            )
        self._validate_schema()
        self._conn.commit()

    def _validate_schema(self) -> None:
        for table_name, expected_columns in _EXPECTED_COLUMNS.items():
            observed_columns = tuple(
                str(row["name"])
                for row in self._conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            )
            if observed_columns != expected_columns:
                raise GraphStoreCorruption(
                    f"OpenAlexGraphStore table {table_name} schema mismatch at {self.db_path}"
                )
            row = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()
            if row is None or _normalize_schema_sql(str(row["sql"])) != _normalize_schema_sql(
                _SCHEMA_SQL[table_name]
            ):
                raise GraphStoreCorruption(
                    f"OpenAlexGraphStore table {table_name} DDL mismatch at {self.db_path}"
                )

    def upsert_work(self, work: OpenAlexWork) -> None:
        payload = work.to_json_object()
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO works (work_id, payload_json, payload_sha256, cached_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(work_id) DO UPDATE SET
                    payload_json=excluded.payload_json,
                    payload_sha256=excluded.payload_sha256,
                    cached_at=excluded.cached_at
                """,
                (
                    work.work_id,
                    payload_json,
                    payload_hash,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                ),
            )

    def get_work(self, work_id: str) -> OpenAlexWork | None:
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT payload_json, payload_sha256 FROM works WHERE work_id = ?",
            (work_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        payload_json = str(row["payload_json"])
        observed_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        if observed_hash != row["payload_sha256"]:
            raise GraphStoreCorruption(f"Cached OpenAlex work hash mismatch: {work_id}")
        payload: object = json.loads(payload_json)
        if not isinstance(payload, dict):
            raise GraphStoreCorruption(f"Cached OpenAlex work is not an object: {work_id}")
        return OpenAlexWork.from_json_object(payload)

    def add_edge(
        self,
        source_work_id: str,
        target_work_id: str,
        edge_kind: str,
        traversal_run_id: str | None = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO edges (
                    source_work_id, target_work_id, edge_kind, traversal_run_id
                ) VALUES (?, ?, ?, ?)
                """,
                (source_work_id, target_work_id, edge_kind, traversal_run_id or ""),
            )

    def edge_targets(self, source_work_id: str, edge_kind: str) -> tuple[str, ...]:
        cursor = self._conn.cursor()
        rows = cursor.execute(
            """
            SELECT DISTINCT target_work_id
            FROM edges
            WHERE source_work_id = ? AND edge_kind = ?
            ORDER BY target_work_id
            """,
            (source_work_id, edge_kind),
        ).fetchall()
        return tuple(str(row["target_work_id"]) for row in rows)

    def edge_count(self, run_id: str | None = None) -> int:
        cursor = self._conn.cursor()
        if run_id is None:
            row = cursor.execute("SELECT COUNT(*) AS n FROM edges").fetchone()
        else:
            row = cursor.execute(
                "SELECT COUNT(*) AS n FROM edges WHERE traversal_run_id = ?",
                (run_id,),
            ).fetchone()
        return int(row["n"])

    def ranking_count(self, run_id: str) -> int:
        cursor = self._conn.cursor()
        row = cursor.execute(
            "SELECT COUNT(*) AS n FROM ranking_scores WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return int(row["n"])

    def start_run(self, seed_ids: tuple[str, ...], policy: Mapping[str, object]) -> str:
        policy_json = json.dumps(dict(policy), sort_keys=True, separators=(",", ":"))
        seed_json = json.dumps(list(seed_ids), sort_keys=True, separators=(",", ":"))
        started_at = datetime.datetime.now(datetime.UTC).isoformat()
        run_id = hashlib.sha256(f"{seed_json}|{policy_json}|{started_at}".encode()).hexdigest()[:16]
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO traversal_runs (
                    run_id, seed_ids_json, policy_json, started_at,
                    completed_at, visited_count, accepted_count
                ) VALUES (?, ?, ?, ?, NULL, 0, 0)
                """,
                (run_id, seed_json, policy_json, started_at),
            )
        return run_id

    def latest_run_id(self) -> str | None:
        """Return the most recently started traversal run ID, or None if there are none."""
        row = self._conn.execute(
            "SELECT run_id FROM traversal_runs ORDER BY started_at DESC, run_id DESC LIMIT 1"
        ).fetchone()
        return str(row["run_id"]) if row is not None else None

    def run_record(self, run_id: str) -> TraversalRunRecord | None:
        """Return stored metadata for one traversal run."""
        row = self._conn.execute(
            """
            SELECT run_id, seed_ids_json, policy_json, started_at, completed_at,
                   visited_count, accepted_count
            FROM traversal_runs
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        return TraversalRunRecord(
            run_id=str(row["run_id"]),
            seed_work_ids=_string_tuple_from_json(str(row["seed_ids_json"]), "seed_ids_json"),
            policy=_policy_from_json(str(row["policy_json"])),
            started_at=str(row["started_at"]),
            completed_at=_optional_str(row["completed_at"]),
            visited_count=int(row["visited_count"]),
            accepted_count=int(row["accepted_count"]),
        )

    def finish_run(self, run_id: str, *, visited_count: int, accepted_count: int) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE traversal_runs
                SET completed_at = ?, visited_count = ?, accepted_count = ?
                WHERE run_id = ?
                """,
                (
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    visited_count,
                    accepted_count,
                    run_id,
                ),
            )

    def store_ranking(self, run_id: str, ranked_works: tuple[OpenAlexWork, ...]) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM ranking_scores WHERE run_id = ?", (run_id,))
            for rank, work in enumerate(ranked_works, start=1):
                self._conn.execute(
                    """
                    INSERT INTO ranking_scores (run_id, work_id, score, rank)
                    VALUES (?, ?, ?, ?)
                    """,
                    (run_id, work.work_id, _ranking_score(work), rank),
                )

    def ranked_works(self, run_id: str) -> tuple[OpenAlexWork, ...]:
        """Return verified works in the stored ranking order for a traversal run."""
        rows = self._conn.execute(
            """
            SELECT work_id
            FROM ranking_scores
            WHERE run_id = ?
            ORDER BY rank ASC, work_id ASC
            """,
            (run_id,),
        ).fetchall()
        works: list[OpenAlexWork] = []
        for row in rows:
            work_id = str(row["work_id"])
            work = self.get_work(work_id)
            if work is None:
                raise GraphStoreCorruption(f"Ranking references missing work: {work_id}")
            works.append(work)
        return tuple(works)

    def edges_for_run(self, run_id: str) -> tuple[GraphEdgeRecord, ...]:
        """Return directed graph edges recorded for a traversal run."""
        rows = self._conn.execute(
            """
            SELECT source_work_id, target_work_id, edge_kind
            FROM edges
            WHERE traversal_run_id = ?
            ORDER BY source_work_id, target_work_id, edge_kind
            """,
            (run_id,),
        ).fetchall()
        return tuple(
            GraphEdgeRecord(
                source_work_id=str(row["source_work_id"]),
                target_work_id=str(row["target_work_id"]),
                edge_kind=str(row["edge_kind"]),
            )
            for row in rows
        )

    def summary(self, run_id: str | None = None) -> dict[str, int | str]:
        cursor = self._conn.cursor()
        works_count = cursor.execute("SELECT COUNT(*) AS n FROM works").fetchone()["n"]
        edges_count = cursor.execute("SELECT COUNT(*) AS n FROM edges").fetchone()["n"]
        runs_count = cursor.execute("SELECT COUNT(*) AS n FROM traversal_runs").fetchone()["n"]
        summary: dict[str, int | str] = {
            "works": int(works_count),
            "edges": int(edges_count),
            "traversal_runs": int(runs_count),
        }
        if run_id is not None:
            row = cursor.execute(
                """
                SELECT visited_count, accepted_count
                FROM traversal_runs
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row is not None:
                summary["run_id"] = run_id
                summary["visited_count"] = int(row["visited_count"])
                summary["accepted_count"] = int(row["accepted_count"])
        return summary


def _ranking_score(work: OpenAlexWork) -> float:
    return float(work.citation_count + (10 if work.is_open_access else 0))


def _string_tuple_from_json(payload_json: str, field_name: str) -> tuple[str, ...]:
    payload: object = json.loads(payload_json)
    if not isinstance(payload, list):
        raise GraphStoreCorruption(f"OpenAlexGraphStore {field_name} must be a list")
    values: list[str] = []
    for value in payload:
        if not isinstance(value, str):
            raise GraphStoreCorruption(f"OpenAlexGraphStore {field_name} must contain strings")
        values.append(value)
    return tuple(values)


def _policy_from_json(payload_json: str) -> dict[str, JsonScalar]:
    payload: object = json.loads(payload_json)
    if not isinstance(payload, dict):
        raise GraphStoreCorruption("OpenAlexGraphStore policy_json must be an object")
    policy: dict[str, JsonScalar] = {}
    for key, value in payload.items():
        if not isinstance(key, str):
            raise GraphStoreCorruption("OpenAlexGraphStore policy_json keys must be strings")
        if not _is_json_scalar(value):
            raise GraphStoreCorruption(f"OpenAlexGraphStore policy_json value invalid: {key}")
        policy[key] = value
    return policy


def _is_json_scalar(value: object) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


__all__ = ["GraphEdgeRecord", "OpenAlexGraphStore", "TraversalRunRecord"]
