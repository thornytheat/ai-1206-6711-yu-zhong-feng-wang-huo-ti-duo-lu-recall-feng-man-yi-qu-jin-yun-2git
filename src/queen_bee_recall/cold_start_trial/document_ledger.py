"""SQLite WAL ledger for idempotent cold-trial result documents and cage reservations.

Invariants enforced by the schema and transaction boundary:

* ``cold_trial_orders.order_id`` is the idempotency key: one replenishment order
  has exactly one current result document.
* ``cold_trial_documents`` is append-only per revision with ``UNIQUE(order_id,
  revision)`` and a ``reissue_of_document_id`` chain; re-issues never overwrite
  prior sheets.
* ``cold_trial_cage_reservations.reservation_key`` (``order_id|lot_id``) is UNIQUE,
  so retries and re-issues can never occupy the same cages twice.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from queen_bee_recall.core import ApiaryWalStore, atomic_write_json

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS cold_trial_orders (
        order_id TEXT PRIMARY KEY,
        payload_hash TEXT NOT NULL,
        request_payload_json TEXT NOT NULL,
        current_document_id TEXT NOT NULL,
        current_revision INTEGER NOT NULL,
        status_code TEXT NOT NULL,
        shippable INTEGER NOT NULL,
        target_queens INTEGER NOT NULL,
        allocated_total_cages INTEGER NOT NULL,
        embargo_policy_version INTEGER NOT NULL,
        embargo_config_hash TEXT NOT NULL,
        trial_policy_version INTEGER NOT NULL,
        trial_rule_hash TEXT NOT NULL,
        created_at_utc TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cold_trial_documents (
        document_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        issue_kind TEXT NOT NULL,
        reissue_of_document_id TEXT,
        reissue_reason TEXT,
        reissue_operator TEXT,
        status_code TEXT NOT NULL,
        shippable INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        document_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL,
        UNIQUE(order_id, revision)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cold_doc_order_rev ON cold_trial_documents(order_id, revision)",
    """
    CREATE TABLE IF NOT EXISTS cold_trial_cage_reservations (
        reservation_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        lot_id TEXT NOT NULL,
        yard_id TEXT NOT NULL,
        reserved_cages INTEGER NOT NULL,
        reservation_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL,
        created_at_utc TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cold_res_order ON cold_trial_cage_reservations(order_id)",
)


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ColdTrialDocumentLedger:
    """Append-only document/revision ledger with idempotent cage reservations."""

    def __init__(self, wal_store: ApiaryWalStore) -> None:
        self._wal = wal_store
        with self._wal.begin_immediate() as conn:
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)

    # --- reads --------------------------------------------------------------

    def get_order_meta(self, order_id: str) -> dict[str, Any] | None:
        with self._wal.begin_immediate() as conn:
            row = conn.execute(
                "SELECT * FROM cold_trial_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_document_row(self, document_id: str) -> dict[str, Any] | None:
        with self._wal.begin_immediate() as conn:
            row = conn.execute(
                "SELECT * FROM cold_trial_documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_current_document(self, order_id: str) -> dict[str, Any] | None:
        meta = self.get_order_meta(order_id)
        if meta is None:
            return None
        row = self.get_document_row(str(meta["current_document_id"]))
        return json.loads(row["document_json"]) if row is not None else None

    def list_revisions(self, order_id: str) -> list[dict[str, Any]]:
        with self._wal.begin_immediate() as conn:
            rows = conn.execute(
                """
                SELECT document_id, order_id, revision, issue_kind,
                       reissue_of_document_id, reissue_reason, reissue_operator,
                       status_code, shippable, content_hash, created_at_utc, document_json
                FROM cold_trial_documents
                WHERE order_id = ?
                ORDER BY revision ASC
                """,
                (order_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["document"] = json.loads(item.pop("document_json"))
            item["shippable"] = bool(int(item["shippable"]))
            result.append(item)
        return result

    def revision_chain(self, order_id: str) -> list[dict[str, Any]]:
        return [
            {
                "document_id": item["document_id"],
                "revision": int(item["revision"]),
                "issue_kind": item["issue_kind"],
                "reissue_of_document_id": item["reissue_of_document_id"],
                "reissue_reason": item["reissue_reason"],
                "status_code": item["status_code"],
                "content_hash": item["content_hash"],
                "issued_at_utc": item["created_at_utc"],
            }
            for item in self.list_revisions(order_id)
        ]

    def list_reservations(self, order_id: str) -> list[dict[str, Any]]:
        with self._wal.begin_immediate() as conn:
            rows = conn.execute(
                """
                SELECT reservation_id, order_id, document_id, revision, lot_id, yard_id,
                       reserved_cages, reservation_key, status, created_at_utc, updated_at_utc
                FROM cold_trial_cage_reservations
                WHERE order_id = ?
                ORDER BY lot_id ASC
                """,
                (order_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_orders(self, limit: int = 50) -> dict[str, Any]:
        if limit <= 0 or limit > 500:
            from queen_bee_recall.core import ApiaryValidationError

            raise ApiaryValidationError("QBR_INVALID_LIMIT", "limit must be in [1, 500]", {"limit": limit})
        with self._wal.begin_immediate() as conn:
            total_row = conn.execute("SELECT COUNT(*) AS cnt FROM cold_trial_orders").fetchone()
            rows = conn.execute(
                """
                SELECT order_id, payload_hash, current_document_id, current_revision,
                       status_code, shippable, target_queens, allocated_total_cages,
                       embargo_policy_version, embargo_config_hash,
                       trial_policy_version, trial_rule_hash,
                       created_at_utc, updated_at_utc
                FROM cold_trial_orders
                ORDER BY updated_at_utc DESC, order_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return {
            "total_orders": int(total_row["cnt"]),
            "orders": [
                {
                    **dict(row),
                    "shippable": bool(int(row["shippable"])),
                }
                for row in rows
            ],
        }

    # --- writes -------------------------------------------------------------

    def create_initial_document(
        self,
        *,
        order_id: str,
        payload_hash: str,
        request_payload: Mapping[str, Any],
        document: Mapping[str, Any],
        reservations: Sequence[Mapping[str, Any]],
    ) -> bool:
        """Insert order + R1 document + reservations atomically.

        Returns ``False`` when the order already exists (caller must replay).
        """
        now_utc = _utc_now_str()
        doc = dict(document)
        totals = dict(doc["totals"])
        binding = dict(doc["policy_binding"])
        with self._wal.begin_immediate() as conn:
            existing = conn.execute(
                "SELECT order_id FROM cold_trial_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if existing is not None:
                return False

            conn.execute(
                """
                INSERT INTO cold_trial_orders (
                    order_id, payload_hash, request_payload_json, current_document_id,
                    current_revision, status_code, shippable, target_queens,
                    allocated_total_cages, embargo_policy_version, embargo_config_hash,
                    trial_policy_version, trial_rule_hash, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    payload_hash,
                    json.dumps(dict(request_payload), sort_keys=True, ensure_ascii=False),
                    doc["document_id"],
                    int(doc["revision"]),
                    doc["status_code"],
                    1 if doc["shippable"] else 0,
                    int(doc["order"]["target_queens"]),
                    int(totals["allocated_total_cages"]),
                    int(binding["embargo_policy_version"]),
                    str(binding["embargo_config_hash"]),
                    int(binding["trial_policy_version"]),
                    str(binding["trial_rule_hash"]),
                    now_utc,
                    now_utc,
                ),
            )
            conn.execute(
                """
                INSERT INTO cold_trial_documents (
                    document_id, order_id, revision, issue_kind, reissue_of_document_id,
                    reissue_reason, reissue_operator, status_code, shippable, content_hash,
                    document_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc["document_id"],
                    order_id,
                    int(doc["revision"]),
                    doc["issue_kind"],
                    doc.get("reissue_of_document_id"),
                    doc.get("reissue_reason"),
                    doc.get("reissue_operator"),
                    doc["status_code"],
                    1 if doc["shippable"] else 0,
                    doc["idempotency"]["content_hash"],
                    json.dumps(doc, sort_keys=True, ensure_ascii=False),
                    now_utc,
                ),
            )
            for res in reservations:
                conn.execute(
                    """
                    INSERT INTO cold_trial_cage_reservations (
                        reservation_id, order_id, document_id, revision, lot_id, yard_id,
                        reserved_cages, reservation_key, status, created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        res["reservation_id"],
                        order_id,
                        res["document_id"],
                        int(res["revision"]),
                        res["lot_id"],
                        res["yard_id"],
                        int(res["reserved_cages"]),
                        res["reservation_key"],
                        res.get("status", "RESERVED"),
                        res.get("created_at_utc", now_utc),
                        now_utc,
                    ),
                )
        return True

    def insert_reissue(self, order_id: str, new_document: Mapping[str, Any]) -> dict[str, Any]:
        """Append a new revision of an existing order without touching reservations."""
        now_utc = _utc_now_str()
        doc = dict(new_document)
        with self._wal.begin_immediate() as conn:
            meta = conn.execute(
                "SELECT current_document_id, current_revision FROM cold_trial_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if meta is None:
                from queen_bee_recall.cold_start_trial.contracts import ColdTrialOrderNotFoundError

                raise ColdTrialOrderNotFoundError(
                    "QBR_COLD_TRIAL_ORDER_NOT_FOUND",
                    f"Cannot reissue unknown cold-trial order '{order_id}'",
                    {"order_id": order_id},
                )
            conn.execute(
                """
                INSERT INTO cold_trial_documents (
                    document_id, order_id, revision, issue_kind, reissue_of_document_id,
                    reissue_reason, reissue_operator, status_code, shippable, content_hash,
                    document_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc["document_id"],
                    order_id,
                    int(doc["revision"]),
                    doc["issue_kind"],
                    doc.get("reissue_of_document_id"),
                    doc.get("reissue_reason"),
                    doc.get("reissue_operator"),
                    doc["status_code"],
                    1 if doc["shippable"] else 0,
                    doc["idempotency"]["content_hash"],
                    json.dumps(doc, sort_keys=True, ensure_ascii=False),
                    now_utc,
                ),
            )
            conn.execute(
                """
                UPDATE cold_trial_orders
                SET current_document_id = ?, current_revision = ?, status_code = ?,
                    shippable = ?, updated_at_utc = ?
                WHERE order_id = ?
                """,
                (
                    doc["document_id"],
                    int(doc["revision"]),
                    doc["status_code"],
                    1 if doc["shippable"] else 0,
                    now_utc,
                    order_id,
                ),
            )
        return dict(doc)

    def export_snapshot(self, output_path: str | Path) -> Path:
        orders = self.list_orders(limit=500)
        documents: list[dict[str, Any]] = []
        reservations: list[dict[str, Any]] = []
        for summary in orders["orders"]:
            oid = summary["order_id"]
            for rev in self.list_revisions(oid):
                documents.append(
                    {
                        "document_id": rev["document_id"],
                        "order_id": oid,
                        "revision": rev["revision"],
                        "issue_kind": rev["issue_kind"],
                        "reissue_of_document_id": rev["reissue_of_document_id"],
                        "content_hash": rev["content_hash"],
                        "document": rev["document"],
                    }
                )
            reservations.extend(self.list_reservations(oid))
        payload = {
            "exported_at_utc": _utc_now_str(),
            "total_orders": orders["total_orders"],
            "total_documents": len(documents),
            "total_reservations": len(reservations),
            "orders": orders["orders"],
            "documents": documents,
            "cage_reservations": reservations,
        }
        return atomic_write_json(output_path, payload)
