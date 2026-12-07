"""Cold-start apiary trial adjudication for heat-embargo replenishment orders.

Public entry points:

* :class:`ColdStartTrialService` — idempotent order submission, faithful reissue,
  order/history queries and ledger export (used by the runtime/CLI/HTTP layer).
* :func:`adjudicate_cold_start_order` — pure deterministic decision core.
* :func:`parse_cold_start_order_payload` — payload validation/normalization.
* :class:`ColdTrialDocumentLedger` — SQLite WAL document/revision/reservation ledger.
* :func:`load_trial_policy` / :func:`trial_policy_hash` — versioned trial rules.
"""

from queen_bee_recall.cold_start_trial.contracts import (
    CODE_EMBARGO_ZONE,
    CODE_IDEMPOTENCY_CONFLICT,
    CODE_ORDER_NOT_FOUND,
    CODE_PEDIGREE_HASH_MISMATCH,
    CODE_MITE_HASH_MISMATCH,
    DECISION_EMBARGO_EXCLUDED,
    DECISION_REJECTED,
    DECISION_TRIAL_APPROVED,
    DOCUMENT_TYPE_TRIAL_ORDER,
    GRADE_A,
    GRADE_B,
    ISSUE_KIND_INITIAL,
    ISSUE_KIND_REISSUE,
    STATUS_COLD_TRIAL_EMPTY_POOL,
    STATUS_COLD_TRIAL_NO_SHIPMENT,
    STATUS_TRIAL_ORDER_ISSUED,
    ColdTrialIdempotencyConflictError,
    ColdTrialOrderDocument,
    ColdTrialOrderNotFoundError,
    EvidenceEvaluation,
    YardDecision,
)
from queen_bee_recall.cold_start_trial.document_ledger import ColdTrialDocumentLedger
from queen_bee_recall.cold_start_trial.policy import (
    DEFAULT_COLD_TRIAL_POLICY,
    load_trial_policy,
    normalize_trial_policy,
    trial_policy_hash,
)
from queen_bee_recall.cold_start_trial.service import ColdStartTrialService
from queen_bee_recall.cold_start_trial.trial_adjudicator import (
    ColdStartOrderInput,
    ColdStartYardInput,
    allocate_trial_cages,
    adjudicate_cold_start_order,
    is_cold_start_payload,
    parse_cold_start_order_payload,
)

__all__ = [
    "CODE_EMBARGO_ZONE",
    "CODE_IDEMPOTENCY_CONFLICT",
    "CODE_ORDER_NOT_FOUND",
    "CODE_PEDIGREE_HASH_MISMATCH",
    "CODE_MITE_HASH_MISMATCH",
    "ColdStartOrderInput",
    "ColdStartTrialService",
    "ColdStartYardInput",
    "ColdTrialDocumentLedger",
    "ColdTrialIdempotencyConflictError",
    "ColdTrialOrderDocument",
    "ColdTrialOrderNotFoundError",
    "DECISION_EMBARGO_EXCLUDED",
    "DECISION_REJECTED",
    "DECISION_TRIAL_APPROVED",
    "DEFAULT_COLD_TRIAL_POLICY",
    "DOCUMENT_TYPE_TRIAL_ORDER",
    "EvidenceEvaluation",
    "GRADE_A",
    "GRADE_B",
    "ISSUE_KIND_INITIAL",
    "ISSUE_KIND_REISSUE",
    "STATUS_COLD_TRIAL_EMPTY_POOL",
    "STATUS_COLD_TRIAL_NO_SHIPMENT",
    "STATUS_TRIAL_ORDER_ISSUED",
    "YardDecision",
    "adjudicate_cold_start_order",
    "allocate_trial_cages",
    "is_cold_start_payload",
    "load_trial_policy",
    "normalize_trial_policy",
    "parse_cold_start_order_payload",
    "trial_policy_hash",
]
