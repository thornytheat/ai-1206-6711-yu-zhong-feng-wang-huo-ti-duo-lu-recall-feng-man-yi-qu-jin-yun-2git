"""Compatibility alias package for :mod:`queen_bee_recall.cold_start_trial`."""

from __future__ import annotations

import importlib
import sys

_CANONICAL = "queen_bee_recall.cold_start_trial"
_SUBMODULES = (
    "contracts",
    "policy",
    "evidence",
    "trial_adjudicator",
    "document_ledger",
    "service",
)

for _name in _SUBMODULES:
    sys.modules[f"queen_bee_recall.cold_trial.{_name}"] = importlib.import_module(
        f"{_CANONICAL}.{_name}"
    )

from queen_bee_recall.cold_start_trial import *  # noqa: E402,F401,F403
from queen_bee_recall.cold_start_trial import (  # noqa: E402
    ColdStartTrialService,
    ColdTrialDocumentLedger,
    ColdTrialIdempotencyConflictError,
    ColdTrialOrderDocument,
    ColdTrialOrderNotFoundError,
    YardDecision,
    adjudicate_cold_start_order,
    is_cold_start_payload,
    load_trial_policy,
    parse_cold_start_order_payload,
    trial_policy_hash,
)

__all__ = [
    "ColdStartTrialService",
    "ColdTrialDocumentLedger",
    "ColdTrialIdempotencyConflictError",
    "ColdTrialOrderDocument",
    "ColdTrialOrderNotFoundError",
    "YardDecision",
    "adjudicate_cold_start_order",
    "is_cold_start_payload",
    "load_trial_policy",
    "parse_cold_start_order_payload",
    "trial_policy_hash",
]
