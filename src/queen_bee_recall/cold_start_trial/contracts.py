"""Contracts for cold-start apiary trial adjudication and the idempotent result document.

The cold-start flow is deliberately separate from the historical-prior recall path:
yards without mailing history must never be ranked by ``historical_propensity`` and
must never reach downstream as if they had an accepted shipping record. Every release
line therefore carries explicit ``COLD_START_TRIAL`` labeling, verified-evidence
checks, a bounded trial quota and a validity window, and the order emits exactly one
immutable shippable result document with a revision chain.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from queen_bee_recall.core import QueenRecallError

# --- Decision vocabulary -----------------------------------------------------

DECISION_TRIAL_APPROVED = "TRIAL_APPROVED"
DECISION_REJECTED = "REJECTED"
DECISION_EMBARGO_EXCLUDED = "EMBARGO_EXCLUDED"

GRADE_A = "A"
GRADE_B = "B"

SUPPLIER_CLASS_COLD_START_TRIAL = "COLD_START_TRIAL"
SUPPLIER_CLASS_COLD_START_REJECTED = "COLD_START_REJECTED"

DOCUMENT_TYPE_TRIAL_ORDER = "COLD_START_TRIAL_SHIPMENT_ORDER"

STATUS_TRIAL_ORDER_ISSUED = "TRIAL_ORDER_ISSUED"
STATUS_COLD_TRIAL_NO_SHIPMENT = "COLD_TRIAL_NO_SHIPMENT"
STATUS_COLD_TRIAL_EMPTY_POOL = "COLD_TRIAL_EMPTY_POOL"

ISSUE_KIND_INITIAL = "INITIAL"
ISSUE_KIND_REISSUE = "REISSUE"

RESERVATION_STATUS_RESERVED = "RESERVED"

# Stable reason codes (also exposed to downstream and audit queries).
CODE_PEDIGREE_MISSING = "QBR_CS_PEDIGREE_EVIDENCE_MISSING"
CODE_PEDIGREE_INVALID = "QBR_CS_PEDIGREE_CERTIFICATE_INVALID"
CODE_PEDIGREE_HASH_MISMATCH = "QBR_CS_PEDIGREE_HASH_MISMATCH"
CODE_PEDIGREE_CHAIN_INCOMPLETE = "QBR_CS_PEDIGREE_CHAIN_INCOMPLETE"
CODE_PEDIGREE_CHAIN_BROKEN = "QBR_CS_PEDIGREE_CHAIN_BROKEN"
CODE_PEDIGREE_EXPIRED = "QBR_CS_PEDIGREE_CERTIFICATE_EXPIRED"
CODE_MITE_MISSING = "QBR_CS_MITE_RECHECK_MISSING"
CODE_MITE_INVALID = "QBR_CS_MITE_RECHECK_REPORT_INVALID"
CODE_MITE_HASH_MISMATCH = "QBR_CS_MITE_RECHECK_HASH_MISMATCH"
CODE_MITE_STALE = "QBR_CS_MITE_RECHECK_STALE"
CODE_MITE_FUTURE_DATED = "QBR_CS_MITE_RECHECK_FUTURE_DATED"
CODE_MITE_LOAD_EXCEEDS_CAP = "QBR_CS_MITE_LOAD_EXCEEDS_TRIAL_CAP"
CODE_RESISTANCE_INSUFFICIENT = "QBR_CS_RESISTANCE_EVIDENCE_INSUFFICIENT"
CODE_EMBARGO_ZONE = "QBR_CS_EMBARGO_ZONE"
CODE_ZERO_STOCK = "QBR_CS_ZERO_AVAILABLE_CAGES"
CODE_MISSING_YARDS = "QBR_CS_MISSING_COLD_START_YARDS"
CODE_ORDER_NOT_FOUND = "QBR_COLD_TRIAL_ORDER_NOT_FOUND"
CODE_IDEMPOTENCY_CONFLICT = "QBR_COLD_TRIAL_IDEMPOTENCY_CONFLICT"


class ColdTrialOrderNotFoundError(QueenRecallError):
    """Requested cold-trial order/document does not exist in the ledger."""

    http_status = 404


class ColdTrialIdempotencyConflictError(QueenRecallError):
    """Same order_id reused with a different payload hash."""

    http_status = 409


@dataclass(frozen=True)
class EvidenceEvaluation:
    """Result of verifying one evidence category (pedigree or mite re-inspection)."""

    category: str
    complete: bool
    grade_a_strength: bool
    reason_codes: tuple[str, ...]
    satisfied_checks: tuple[str, ...]
    checks: dict[str, Any]
    score: float
    normalized: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "complete": self.complete,
            "grade_a_strength": self.grade_a_strength,
            "reason_codes": list(self.reason_codes),
            "satisfied_checks": list(self.satisfied_checks),
            "checks": dict(self.checks),
            "score": round(self.score, 6),
            "normalized": dict(self.normalized),
        }


@dataclass(frozen=True)
class YardDecision:
    """Per-yard cold-start adjudication result carried on the result document."""

    lot_id: str
    yard_id: str
    yard_name: str
    yard_region: str
    subspecies: str
    mating_line: str
    mailing_history_count: int
    decision: str
    grade: str | None
    evidence_score: float
    reason_codes: tuple[str, ...]
    satisfied_checks: tuple[str, ...]
    evidence_checks: dict[str, Any]
    trial_quota_cap: int
    allocated_cages: int
    trial_valid_from_utc: str | None
    trial_valid_until_utc: str | None
    reservation_id: str | None
    embargo_ticket: dict[str, Any] | None
    labels: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "yard_id": self.yard_id,
            "yard_name": self.yard_name,
            "yard_region": self.yard_region,
            "subspecies": self.subspecies,
            "mating_line": self.mating_line,
            "mailing_history_count": self.mailing_history_count,
            "supplier_class": (
                SUPPLIER_CLASS_COLD_START_TRIAL
                if self.decision == DECISION_TRIAL_APPROVED
                else SUPPLIER_CLASS_COLD_START_REJECTED
            ),
            "decision": self.decision,
            "decision_grade": self.grade,
            "evidence_score": round(self.evidence_score, 6),
            "reason_codes": list(self.reason_codes),
            "satisfied_checks": list(self.satisfied_checks),
            "evidence_checks": dict(self.evidence_checks),
            "trial_quota_cap": self.trial_quota_cap,
            "allocated_cages": self.allocated_cages,
            "trial_valid_from_utc": self.trial_valid_from_utc,
            "trial_valid_until_utc": self.trial_valid_until_utc,
            "reservation_id": self.reservation_id,
            "embargo_ticket": self.embargo_ticket,
            "labels": list(self.labels),
        }


@dataclass(frozen=True)
class ColdTrialOrderDocument:
    """The single immutable shippable result document for one replenishment order."""

    document_id: str
    order_id: str
    revision: int
    issue_kind: str
    status_code: str
    shippable: bool
    order_snapshot: dict[str, Any]
    decision_time_utc: str
    issued_at_utc: str
    operator: str
    payload_hash: str
    content_hash: str
    embargo_policy_version: int
    embargo_config_hash: str
    embargo_policy_snapshot: dict[str, Any]
    trial_policy_version: int
    trial_rule_hash: str
    trial_policy_snapshot: dict[str, Any]
    acceptance_notice: dict[str, Any]
    totals: dict[str, Any]
    decisions: tuple[YardDecision, ...]
    reservations: tuple[dict[str, Any], ...]
    reissue_of_document_id: str | None = None
    reissue_reason: str | None = None
    reissue_operator: str | None = None
    reissued_at_utc: str | None = None

    def business_content(self) -> dict[str, Any]:
        """Stable business projection whose SHA-256 is ``content_hash``."""
        return {
            "document_type": DOCUMENT_TYPE_TRIAL_ORDER,
            "order_id": self.order_id,
            "decision_time_utc": self.decision_time_utc,
            "order": self.order_snapshot,
            "policy_binding": {
                "embargo_policy_version": self.embargo_policy_version,
                "embargo_config_hash": self.embargo_config_hash,
                "embargo_policy_snapshot": self.embargo_policy_snapshot,
                "trial_policy_version": self.trial_policy_version,
                "trial_rule_hash": self.trial_rule_hash,
                "trial_policy_snapshot": self.trial_policy_snapshot,
            },
            "acceptance_notice": self.acceptance_notice,
            "totals": self.totals,
            "decisions": [d.to_dict() for d in self.decisions],
            # Operational wall-clock timestamps are audit metadata, not business
            # conclusion content; exclude them so the fingerprint is replay-stable.
            "cage_reservations": [
                {key: value for key, value in dict(r).items() if key != "created_at_utc"}
                for r in self.reservations
            ],
        }

    def to_dict(self) -> dict[str, Any]:
        decision_dicts = [d.to_dict() for d in self.decisions]
        release_lines = [
            {
                **d.to_dict(),
                "document_id": self.document_id,
                "document_type": DOCUMENT_TYPE_TRIAL_ORDER,
                "shipment_eligible": True,
            }
            for d in self.decisions
            if d.decision == DECISION_TRIAL_APPROVED and d.allocated_cages > 0
        ]
        rejected = [d.to_dict() for d in self.decisions if d.decision == DECISION_REJECTED]
        embargo_excluded = [
            {
                "lot_id": d.lot_id,
                "yard_id": d.yard_id,
                "yard_name": d.yard_name,
                "yard_region": d.yard_region,
                "decision": d.decision,
                "reason_codes": list(d.reason_codes),
                "embargo_ticket": d.embargo_ticket,
            }
            for d in self.decisions
            if d.decision == DECISION_EMBARGO_EXCLUDED
        ]
        return {
            "schema_version": "1.0",
            "document_type": DOCUMENT_TYPE_TRIAL_ORDER,
            "document_id": self.document_id,
            "order_id": self.order_id,
            "revision": self.revision,
            "issue_kind": self.issue_kind,
            "reissue_of_document_id": self.reissue_of_document_id,
            "reissue_reason": self.reissue_reason,
            "reissue_operator": self.reissue_operator,
            "issued_at_utc": self.issued_at_utc,
            "reissued_at_utc": self.reissued_at_utc,
            "operator": self.operator,
            "status_code": self.status_code,
            "shippable": self.shippable,
            "idempotency": {
                "payload_hash": self.payload_hash,
                "content_hash": self.content_hash,
            },
            "order": dict(self.order_snapshot),
            "decision_time_utc": self.decision_time_utc,
            "policy_binding": {
                "embargo_policy_version": self.embargo_policy_version,
                "embargo_config_hash": self.embargo_config_hash,
                "embargo_policy_snapshot": dict(self.embargo_policy_snapshot),
                "trial_policy_version": self.trial_policy_version,
                "trial_rule_hash": self.trial_rule_hash,
                "trial_policy_snapshot": dict(self.trial_policy_snapshot),
            },
            "acceptance_notice": dict(self.acceptance_notice),
            "totals": dict(self.totals),
            "decisions": decision_dicts,
            "release_lines": release_lines,
            "rejected_decisions": rejected,
            "embargo_excluded": embargo_excluded,
            "cage_reservations": [dict(r) for r in self.reservations],
        }
