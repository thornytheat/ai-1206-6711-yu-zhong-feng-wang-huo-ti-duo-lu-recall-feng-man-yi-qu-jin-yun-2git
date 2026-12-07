"""Data contracts for persisted queen recall audit logs and intercept archives."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QueenAuditRecord:
    """Persisted config-hash-bound snapshot of one queen recall execution."""

    audit_id: str
    request_id: str
    apiary_name: str
    destination_region: str
    policy_version: int
    config_hash: str
    status_code: str
    ood_rejected: bool
    eligible_count: int
    intercepted_count: int
    allocated_total_cages: int
    target_queens: int
    recorded_at_utc: str
    allocations: tuple[dict[str, Any], ...] = ()
    intercept_tickets: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "request_id": self.request_id,
            "apiary_name": self.apiary_name,
            "destination_region": self.destination_region,
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
            "status_code": self.status_code,
            "ood_rejected": self.ood_rejected,
            "eligible_count": self.eligible_count,
            "intercepted_count": self.intercepted_count,
            "allocated_total_cages": self.allocated_total_cages,
            "target_queens": self.target_queens,
            "recorded_at_utc": self.recorded_at_utc,
            "allocations": list(self.allocations),
            "intercept_tickets": list(self.intercept_tickets),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class AuditQueryResult:
    """Query result returned from the queen recall and intercept audit book."""

    active_config_hash: str
    total_records: int
    matched_records: int
    cache_hit: bool
    records: tuple[QueenAuditRecord, ...]
    hub_diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "total_records": self.total_records,
            "matched_records": self.matched_records,
            "cache_hit": self.cache_hit,
            "records": [r.to_dict() for r in self.records],
            "hub_diagnostics": dict(self.hub_diagnostics),
        }
