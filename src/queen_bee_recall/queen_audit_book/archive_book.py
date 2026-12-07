"""SQLite WAL audit archive and atomic JSON snapshot exporter."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from queen_bee_recall.cage_quota_mix.contracts import CageAllocationPlan
from queen_bee_recall.core import (
    ApiaryValidationError,
    ApiaryWalStore,
    atomic_write_json,
)
from queen_bee_recall.mite_zone_gate.contracts import EmbargoGateReport
from queen_bee_recall.queen_audit_book.contracts import AuditQueryResult, QueenAuditRecord
from queen_bee_recall.queen_debias_cal.contracts import DebiasedQueenPool

_AUDIT_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS queen_audit_entries (
        audit_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL,
        apiary_name TEXT NOT NULL,
        destination_region TEXT NOT NULL,
        policy_version INTEGER NOT NULL,
        config_hash TEXT NOT NULL,
        status_code TEXT NOT NULL,
        ood_rejected INTEGER NOT NULL,
        eligible_count INTEGER NOT NULL,
        intercepted_count INTEGER NOT NULL,
        allocated_total_cages INTEGER NOT NULL,
        target_queens INTEGER NOT NULL,
        allocations_json TEXT NOT NULL,
        tickets_json TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        recorded_at_utc TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_queen_audit_req ON queen_audit_entries(request_id)",
    "CREATE INDEX IF NOT EXISTS idx_queen_audit_hash ON queen_audit_entries(config_hash)",
)


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class QueenAuditBookRepository:
    """Persists config-hash-bound recall outcomes and embargo intercept tickets."""

    def __init__(self, wal_store: ApiaryWalStore) -> None:
        self._wal = wal_store
        with self._wal.begin_immediate() as conn:
            for stmt in _AUDIT_SCHEMA_STATEMENTS:
                conn.execute(stmt)

    def record_execution(
        self,
        request_id: str,
        apiary_name: str,
        destination_region: str,
        policy_version: int,
        config_hash: str,
        status_code: str,
        target_queens: int,
        gate_report: EmbargoGateReport,
        calibrated_pool: DebiasedQueenPool,
        allocation_plan: CageAllocationPlan,
        extra_metadata: Mapping[str, Any] | None = None,
    ) -> QueenAuditRecord:
        now_utc = _utc_now_str()
        with self._wal.begin_immediate() as conn:
            seq_row = conn.execute("SELECT COUNT(*) AS cnt FROM queen_audit_entries").fetchone()
            next_seq = int(seq_row["cnt"]) + 1
            audit_id = f"AUD-{next_seq:06d}-{request_id}"
            alloc_list = [a.to_dict() for a in allocation_plan.allocations]
            ticket_list = [t.to_dict() for t in gate_report.intercept_tickets]
            meta = {
                "free_energy": round(calibrated_pool.free_energy, 6),
                "domain_token_ratio": round(calibrated_pool.domain_token_ratio, 6),
                "decimal_probability_sum": calibrated_pool.decimal_probability_sum,
                "conservation_verified": allocation_plan.conservation_verified,
                **(dict(extra_metadata or {})),
            }
            conn.execute(
                """
                INSERT INTO queen_audit_entries (
                    audit_id, request_id, apiary_name, destination_region,
                    policy_version, config_hash, status_code, ood_rejected,
                    eligible_count, intercepted_count, allocated_total_cages,
                    target_queens, allocations_json, tickets_json, metadata_json,
                    recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    request_id,
                    apiary_name,
                    destination_region,
                    policy_version,
                    config_hash,
                    status_code,
                    1 if calibrated_pool.ood_rejected else 0,
                    len(gate_report.eligible_candidates),
                    len(gate_report.intercept_tickets),
                    allocation_plan.allocated_total_cages,
                    target_queens,
                    json.dumps(alloc_list, sort_keys=True, ensure_ascii=False),
                    json.dumps(ticket_list, sort_keys=True, ensure_ascii=False),
                    json.dumps(meta, sort_keys=True, ensure_ascii=False),
                    now_utc,
                ),
            )

        return QueenAuditRecord(
            audit_id=audit_id,
            request_id=request_id,
            apiary_name=apiary_name,
            destination_region=destination_region,
            policy_version=policy_version,
            config_hash=config_hash,
            status_code=status_code,
            ood_rejected=calibrated_pool.ood_rejected,
            eligible_count=len(gate_report.eligible_candidates),
            intercepted_count=len(gate_report.intercept_tickets),
            allocated_total_cages=allocation_plan.allocated_total_cages,
            target_queens=target_queens,
            recorded_at_utc=now_utc,
            allocations=tuple(alloc_list),
            intercept_tickets=tuple(ticket_list),
            metadata=meta,
        )

    def fetch_records(
        self,
        request_id: str | None = None,
        config_hash: str | None = None,
        limit: int = 50,
    ) -> tuple[int, list[QueenAuditRecord]]:
        if limit <= 0 or limit > 500:
            raise ApiaryValidationError("QBR_INVALID_LIMIT", "Audit query limit must be in [1, 500]", {"limit": limit})

        clauses: list[str] = []
        params: list[Any] = []
        if request_id:
            clauses.append("request_id = ?")
            params.append(request_id)
        if config_hash:
            clauses.append("config_hash = ?")
            params.append(config_hash)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM queen_audit_entries
            {where_sql}
            ORDER BY recorded_at_utc DESC, audit_id DESC
            LIMIT ?
        """
        params.append(limit)

        with self._wal.begin_immediate() as conn:
            total_row = conn.execute("SELECT COUNT(*) AS cnt FROM queen_audit_entries").fetchone()
            total_count = int(total_row["cnt"])
            rows = conn.execute(sql, tuple(params)).fetchall()

        records: list[QueenAuditRecord] = []
        for row in rows:
            records.append(
                QueenAuditRecord(
                    audit_id=str(row["audit_id"]),
                    request_id=str(row["request_id"]),
                    apiary_name=str(row["apiary_name"]),
                    destination_region=str(row["destination_region"]),
                    policy_version=int(row["policy_version"]),
                    config_hash=str(row["config_hash"]),
                    status_code=str(row["status_code"]),
                    ood_rejected=bool(int(row["ood_rejected"])),
                    eligible_count=int(row["eligible_count"]),
                    intercepted_count=int(row["intercepted_count"]),
                    allocated_total_cages=int(row["allocated_total_cages"]),
                    target_queens=int(row["target_queens"]),
                    recorded_at_utc=str(row["recorded_at_utc"]),
                    allocations=tuple(json.loads(row["allocations_json"])),
                    intercept_tickets=tuple(json.loads(row["tickets_json"])),
                    metadata=dict(json.loads(row["metadata_json"])),
                )
            )
        return total_count, records

    def export_snapshot(self, output_path: str | Path, active_config_hash: str) -> Path:
        total, records = self.fetch_records(limit=500)
        payload = {
            "active_config_hash": active_config_hash,
            "exported_at_utc": _utc_now_str(),
            "total_records": total,
            "records": [r.to_dict() for r in records],
        }
        return atomic_write_json(output_path, payload)
