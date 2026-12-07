"""Data contracts for varroa quarantine and thermal embargo gate decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from queen_bee_recall.breeder_tri_hit.contracts import RecalledQueenCandidate


@dataclass(frozen=True)
class MatchedEmbargoRule:
    """Single rule hit recorded during priority arbitration."""

    rule_id: str
    rule_type: str
    priority: int
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_type": self.rule_type,
            "priority": self.priority,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class InterceptTicket:
    """Structured shipping intercept ticket emitted when a lot is embargoed."""

    ticket_id: str
    request_id: str
    lot_id: str
    yard_region: str
    destination_region: str
    primary_rule_type: str
    primary_rule_id: str
    primary_priority: int
    intercept_code: str
    matched_rules: tuple[MatchedEmbargoRule, ...]
    policy_version: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "request_id": self.request_id,
            "lot_id": self.lot_id,
            "yard_region": self.yard_region,
            "destination_region": self.destination_region,
            "primary_rule_type": self.primary_rule_type,
            "primary_rule_id": self.primary_rule_id,
            "primary_priority": self.primary_priority,
            "intercept_code": self.intercept_code,
            "conflict_count": len(self.matched_rules),
            "matched_rules": [m.to_dict() for m in self.matched_rules],
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class EmbargoGateReport:
    """Partitioned eligible queen candidates and intercepted shipping tickets."""

    request_id: str
    status_code: str
    policy_version: int
    config_hash: str
    eligible_candidates: tuple[RecalledQueenCandidate, ...]
    intercept_tickets: tuple[InterceptTicket, ...]
    cache_hit: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status_code": self.status_code,
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
            "eligible_count": len(self.eligible_candidates),
            "intercepted_count": len(self.intercept_tickets),
            "cache_hit": self.cache_hit,
            "eligible_lot_ids": [c.lot.lot_id for c in self.eligible_candidates],
            "intercept_tickets": [t.to_dict() for t in self.intercept_tickets],
            "metadata": dict(self.metadata),
        }
