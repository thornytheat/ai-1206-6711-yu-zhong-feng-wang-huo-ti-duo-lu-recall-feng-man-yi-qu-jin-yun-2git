"""Public facade service for queen recall and embargo audit book queries and exports."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from queen_bee_recall.cage_quota_mix.contracts import CageAllocationPlan
from queen_bee_recall.core import ApiaryWalStore, PolicyInvalidationRegistry
from queen_bee_recall.mite_zone_gate.contracts import EmbargoGateReport
from queen_bee_recall.queen_audit_book.archive_book import QueenAuditBookRepository
from queen_bee_recall.queen_audit_book.contracts import AuditQueryResult, QueenAuditRecord
from queen_bee_recall.queen_debias_cal.contracts import DebiasedQueenPool


class QueenAuditBookService:
    """Records and queries config-hash-bound recall snapshots with cache invalidation."""

    MODULE_NAME = "queen_audit_book"

    def __init__(
        self,
        wal_store: ApiaryWalStore,
        invalidation_hub: PolicyInvalidationRegistry,
    ) -> None:
        self._hub = invalidation_hub
        self._hub.register_module(self.MODULE_NAME)
        self._repo = QueenAuditBookRepository(wal_store)

    def record(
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
        record = self._repo.record_execution(
            request_id=request_id,
            apiary_name=apiary_name,
            destination_region=destination_region,
            policy_version=policy_version,
            config_hash=config_hash,
            status_code=status_code,
            target_queens=target_queens,
            gate_report=gate_report,
            calibrated_pool=calibrated_pool,
            allocation_plan=allocation_plan,
            extra_metadata=extra_metadata,
        )
        self._hub.invalidate_module(self.MODULE_NAME)
        return record

    def query(
        self,
        request_id: str | None = None,
        config_hash: str | None = None,
        limit: int = 50,
    ) -> AuditQueryResult:
        active_hash = self._hub.active_hash
        cache_key = f"q|{request_id or '*'}|{config_hash or '*'}|{limit}"
        cached = self._hub.cache_get(self.MODULE_NAME, cache_key)
        if isinstance(cached, AuditQueryResult) and cached.active_config_hash == active_hash:
            return replace(cached, cache_hit=True, hub_diagnostics=self._hub.diagnostics())

        total, records = self._repo.fetch_records(
            request_id=request_id,
            config_hash=config_hash,
            limit=limit,
        )
        result = AuditQueryResult(
            active_config_hash=active_hash,
            total_records=total,
            matched_records=len(records),
            cache_hit=False,
            records=tuple(records),
            hub_diagnostics=self._hub.diagnostics(),
        )
        self._hub.cache_set(self.MODULE_NAME, cache_key, result)
        return result

    def export_json(self, output_path: str | Path) -> Path:
        return self._repo.export_snapshot(output_path=output_path, active_config_hash=self._hub.active_hash)
