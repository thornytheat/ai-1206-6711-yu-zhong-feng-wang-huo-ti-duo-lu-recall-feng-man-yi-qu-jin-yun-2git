"""Versioned adjudication policy for cold-start trial orders.

The policy is a pure JSON-serializable mapping with a canonical SHA-256 hash. Every
result document snapshots the exact policy version/hash it was decided under, so later
rule updates never rewrite or void historical conclusions.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Mapping

from queen_bee_recall.core import ApiaryValidationError, compute_config_hash, load_json_file

DEFAULT_COLD_TRIAL_POLICY: dict[str, Any] = {
    "policy_version": 1,
    "rule_name": "cold_start_trial_evidence_adjudication",
    "require_pedigree": True,
    "require_mite_recheck": True,
    "require_hash_verification": True,
    "pedigree_min_generations_grade_b": 2,
    "pedigree_min_generations_grade_a": 3,
    "mite_recheck_max_age_days": 45,
    "mite_recheck_max_load_pct": 1.0,
    "min_vsh_score": 0.60,
    "min_hygienic_removal_pct": 80.0,
    "grade_a_min_evidence_score": 0.80,
    "grade_a_quota_per_yard": 12,
    "grade_b_quota_per_yard": 6,
    "max_trial_cages_per_yard": 20,
    "max_trial_cages_per_order": 60,
    "grade_a_validity_days": 21,
    "grade_b_validity_days": 10,
    "decision_anchor": "order_request_time_utc",
}

_INT_FIELDS = (
    "policy_version",
    "pedigree_min_generations_grade_b",
    "pedigree_min_generations_grade_a",
    "mite_recheck_max_age_days",
    "grade_a_quota_per_yard",
    "grade_b_quota_per_yard",
    "max_trial_cages_per_yard",
    "max_trial_cages_per_order",
    "grade_a_validity_days",
    "grade_b_validity_days",
)
_FLOAT_FIELDS = (
    "mite_recheck_max_load_pct",
    "min_vsh_score",
    "min_hygienic_removal_pct",
    "grade_a_min_evidence_score",
)
_BOOL_FIELDS = (
    "require_pedigree",
    "require_mite_recheck",
    "require_hash_verification",
)


def normalize_trial_policy(raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Merge an override onto defaults and validate every threshold."""
    policy = copy.deepcopy(DEFAULT_COLD_TRIAL_POLICY)
    if raw is not None:
        if not isinstance(raw, Mapping):
            raise ApiaryValidationError(
                "QBR_CS_INVALID_TRIAL_POLICY",
                "Cold-start trial policy must be a JSON object",
                {"value_type": type(raw).__name__},
            )
        for key, value in raw.items():
            if key in policy or key in ("description",):
                policy[key] = value

    for key in _INT_FIELDS:
        value = policy[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiaryValidationError(
                "QBR_CS_INVALID_TRIAL_POLICY",
                f"Policy field '{key}' must be an integer",
                {"field": key, "value": value},
            )
        if key != "policy_version" and value <= 0:
            raise ApiaryValidationError(
                "QBR_CS_INVALID_TRIAL_POLICY",
                f"Policy field '{key}' must be positive",
                {"field": key, "value": value},
            )
        if key == "policy_version" and value <= 0:
            raise ApiaryValidationError(
                "QBR_CS_INVALID_TRIAL_POLICY",
                "policy_version must be positive",
                {"value": value},
            )

    for key in _FLOAT_FIELDS:
        value = policy[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ApiaryValidationError(
                "QBR_CS_INVALID_TRIAL_POLICY",
                f"Policy field '{key}' must be numeric",
                {"field": key, "value": value},
            )
        policy[key] = float(value)

    if not (0.0 <= policy["mite_recheck_max_load_pct"] <= 25.0):
        raise ApiaryValidationError("QBR_CS_INVALID_TRIAL_POLICY", "mite_recheck_max_load_pct out of range", {})
    if not (0.0 <= policy["min_vsh_score"] <= 1.0):
        raise ApiaryValidationError("QBR_CS_INVALID_TRIAL_POLICY", "min_vsh_score must be in [0,1]", {})
    if not (0.0 <= policy["min_hygienic_removal_pct"] <= 100.0):
        raise ApiaryValidationError("QBR_CS_INVALID_TRIAL_POLICY", "min_hygienic_removal_pct must be in [0,100]", {})
    if not (0.0 <= policy["grade_a_min_evidence_score"] <= 1.0):
        raise ApiaryValidationError("QBR_CS_INVALID_TRIAL_POLICY", "grade_a_min_evidence_score must be in [0,1]", {})
    if policy["pedigree_min_generations_grade_a"] < policy["pedigree_min_generations_grade_b"]:
        raise ApiaryValidationError(
            "QBR_CS_INVALID_TRIAL_POLICY",
            "grade-A pedigree generation requirement cannot be below grade-B",
            {},
        )
    if policy["grade_a_quota_per_yard"] < policy["grade_b_quota_per_yard"]:
        raise ApiaryValidationError(
            "QBR_CS_INVALID_TRIAL_POLICY",
            "grade-A quota cannot be below grade-B quota",
            {},
        )
    if policy["grade_a_validity_days"] < policy["grade_b_validity_days"]:
        raise ApiaryValidationError(
            "QBR_CS_INVALID_TRIAL_POLICY",
            "grade-A validity window cannot be shorter than grade-B",
            {},
        )
    for key in _BOOL_FIELDS:
        if not isinstance(policy[key], bool):
            raise ApiaryValidationError(
                "QBR_CS_INVALID_TRIAL_POLICY",
                f"Policy field '{key}' must be boolean",
                {"field": key},
            )
    policy["rule_name"] = str(policy.get("rule_name") or DEFAULT_COLD_TRIAL_POLICY["rule_name"])
    policy["decision_anchor"] = str(policy.get("decision_anchor") or DEFAULT_COLD_TRIAL_POLICY["decision_anchor"])
    return policy


def trial_policy_hash(policy: Mapping[str, Any]) -> str:
    """Canonical SHA-256 over the normalized policy (versioned rule fingerprint)."""
    return compute_config_hash(normalize_trial_policy(policy))


def load_trial_policy(source: str | Path | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Load a policy from a JSON path, a mapping override, or built-in defaults."""
    if source is None:
        return normalize_trial_policy(None)
    if isinstance(source, Mapping):
        return normalize_trial_policy(source)
    raw = load_json_file(Path(source))
    if not isinstance(raw, Mapping):
        raise ApiaryValidationError(
            "QBR_CS_INVALID_TRIAL_POLICY",
            "Cold-start trial policy file must contain a JSON object",
            {"path": str(source)},
        )
    return normalize_trial_policy(raw)
