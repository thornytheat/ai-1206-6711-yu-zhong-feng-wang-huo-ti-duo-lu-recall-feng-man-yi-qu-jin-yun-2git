"""Verifiable pedigree and varroa-resistance re-inspection evidence checks.

"Verifiable" here means every evidence bundle carries a canonical SHA-256
fingerprint over its own content (the ``*_hash`` field is excluded from the
signed projection), an authoritative ``verification_status``, parseable time
bounds, and internally consistent lineage / assay fields. The adjudication never
trusts free-text claims alone: a missing, tampered, stale or internally broken
evidence bundle produces a stable reason code and the yard is rejected (or kept
out of the release pool by the embargo gate).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from queen_bee_recall.core import parse_utc_timestamp
from queen_bee_recall.cold_start_trial.contracts import (
    CODE_MITE_FUTURE_DATED,
    CODE_MITE_HASH_MISMATCH,
    CODE_MITE_INVALID,
    CODE_MITE_LOAD_EXCEEDS_CAP,
    CODE_MITE_MISSING,
    CODE_MITE_STALE,
    CODE_PEDIGREE_CHAIN_BROKEN,
    CODE_PEDIGREE_CHAIN_INCOMPLETE,
    CODE_PEDIGREE_EXPIRED,
    CODE_PEDIGREE_HASH_MISMATCH,
    CODE_PEDIGREE_INVALID,
    CODE_PEDIGREE_MISSING,
    CODE_RESISTANCE_INSUFFICIENT,
    EvidenceEvaluation,
)

VERIFIED_STATUSES = frozenset({"verified", "authority_verified", "certified", "ok"})
HASH_ALGORITHM_PREFIX = "sha256:"


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_evidence_hash(evidence: Mapping[str, Any], hash_field: str) -> str:
    """SHA-256 over the canonical evidence body excluding the hash field itself."""
    body = {key: value for key, value in evidence.items() if key != hash_field}
    return hashlib.sha256(canonical_json_bytes(body)).hexdigest()


def _claimed_hash(evidence: Mapping[str, Any], hash_field: str) -> str | None:
    raw = evidence.get(hash_field)
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text.startswith(HASH_ALGORITHM_PREFIX):
        text = text[len(HASH_ALGORITHM_PREFIX):]
    return text or None


def verify_evidence_hash(evidence: Mapping[str, Any], hash_field: str) -> tuple[bool, bool]:
    """Return ``(hash_present, hash_valid)``."""
    claimed = _claimed_hash(evidence, hash_field)
    if claimed is None:
        return False, False
    actual = compute_evidence_hash(evidence, hash_field)
    return True, hmac_equal_hex(claimed, actual)


def hmac_equal_hex(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a, b)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _parse_optional_dt(value: Any) -> datetime | None:
    if value is None or str(value).strip() == "":
        return None
    return parse_utc_timestamp(str(value))


def evaluate_pedigree(
    raw: Any,
    as_of_dt: datetime,
    policy: Mapping[str, Any],
) -> EvidenceEvaluation:
    """Verify a pedigree/lineage certificate bundle and score its strength."""
    checks: dict[str, Any] = {
        "pedigree_present": isinstance(raw, Mapping),
        "pedigree_verified": False,
        "pedigree_hash_present": False,
        "pedigree_hash_valid": False,
        "pedigree_generations": 0,
        "pedigree_chain_consistent": False,
        "pedigree_certificate_id": None,
        "pedigree_issuer": None,
        "pedigree_issued_at_utc": None,
    }
    codes: list[str] = []
    satisfied: list[str] = []
    score = 0.0

    if not isinstance(raw, Mapping):
        if bool(policy.get("require_pedigree", True)):
            codes.append(CODE_PEDIGREE_MISSING)
        return EvidenceEvaluation(
            category="pedigree",
            complete=False,
            grade_a_strength=False,
            reason_codes=tuple(codes),
            satisfied_checks=(),
            checks=checks,
            score=0.0,
            normalized={},
        )

    cert_id = str(raw.get("certificate_id") or raw.get("pedigree_certificate_id") or "").strip()
    issuer = str(raw.get("issuer") or raw.get("registry") or raw.get("authority") or "").strip()
    status = str(raw.get("verification_status") or raw.get("status") or "").strip().lower()
    issued_dt = _parse_optional_dt(raw.get("issued_at_utc") or raw.get("certified_at_utc"))
    checks["pedigree_certificate_id"] = cert_id or None
    checks["pedigree_issuer"] = issuer or None
    checks["pedigree_issued_at_utc"] = issued_dt.isoformat().replace("+00:00", "Z") if issued_dt else None

    identity_ok = bool(cert_id) and bool(issuer) and status in VERIFIED_STATUSES and issued_dt is not None
    checks["pedigree_verified"] = identity_ok
    if not identity_ok:
        codes.append(CODE_PEDIGREE_INVALID)
        if not cert_id or not issuer:
            checks["pedigree_invalid_reason"] = "missing certificate_id or issuer"
        elif status not in VERIFIED_STATUSES:
            checks["pedigree_invalid_reason"] = f"verification_status='{status}' is not authority-verified"
        else:
            checks["pedigree_invalid_reason"] = "missing or malformed issued_at_utc"

    hash_present, hash_valid = verify_evidence_hash(raw, "certificate_hash")
    checks["pedigree_hash_present"] = hash_present
    checks["pedigree_hash_valid"] = hash_valid
    if bool(policy.get("require_hash_verification", True)):
        if not hash_present:
            codes.append(CODE_PEDIGREE_HASH_MISMATCH)
            checks["pedigree_hash_failure"] = "certificate_hash absent"
        elif not hash_valid:
            codes.append(CODE_PEDIGREE_HASH_MISMATCH)
            checks["pedigree_hash_failure"] = "canonical hash recomputation mismatch (possible tampering)"
        else:
            satisfied.append("pedigree_hash_verified")
            score += 0.20

    # Optional certificate validity window.
    valid_until_dt = _parse_optional_dt(raw.get("valid_until_utc"))
    if valid_until_dt is not None and as_of_dt > valid_until_dt:
        codes.append(CODE_PEDIGREE_EXPIRED)
        checks["pedigree_expired"] = True
    else:
        checks["pedigree_expired"] = False

    chain_raw = raw.get("lineage_chain") or raw.get("generations") or raw.get("chain")
    links = _normalize_lineage_chain(chain_raw)
    checks["pedigree_generations"] = len(links)

    min_b = int(policy["pedigree_min_generations_grade_b"])
    min_a = int(policy["pedigree_min_generations_grade_a"])
    chain_complete = len(links) >= min_b
    chain_consistent = _lineage_chain_consistent(links) if links else False
    checks["pedigree_chain_consistent"] = chain_consistent

    if not links:
        codes.append(CODE_PEDIGREE_CHAIN_INCOMPLETE)
    elif len(links) < min_b:
        codes.append(CODE_PEDIGREE_CHAIN_INCOMPLETE)
        checks["pedigree_chain_failure"] = f"needs at least {min_b} verifiable generations, got {len(links)}"
    elif not chain_consistent:
        codes.append(CODE_PEDIGREE_CHAIN_BROKEN)
        checks["pedigree_chain_failure"] = "generation links do not form a continuous dam/sire chain"
    else:
        satisfied.append("pedigree_chain_verified")
        depth_ratio = min(1.0, len(links) / max(min_a, 1))
        score += 0.45 * depth_ratio
        if len(links) >= min_a:
            satisfied.append("pedigree_grade_a_depth")
            score += 0.10

    if identity_ok:
        satisfied.append("pedigree_authority_verified")
        score += 0.15

    complete = not codes
    grade_a_strength = complete and len(links) >= min_a and chain_consistent and hash_valid and identity_ok
    score = _clamp01(score)
    checks["pedigree_score_component"] = round(score, 6)
    return EvidenceEvaluation(
        category="pedigree",
        complete=complete,
        grade_a_strength=grade_a_strength,
        reason_codes=tuple(dict.fromkeys(codes)),
        satisfied_checks=tuple(satisfied),
        checks=checks,
        score=score,
        normalized={
            "certificate_id": cert_id,
            "issuer": issuer,
            "verification_status": status,
            "generations": len(links),
            "chain": links,
        },
    )


def _normalize_lineage_chain(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    links: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        try:
            generation = int(item.get("generation"))
        except (TypeError, ValueError):
            continue
        queen_id = str(item.get("queen_id") or item.get("queen_code") or "").strip()
        record_ref = str(item.get("record_ref") or item.get("archive_ref") or item.get("certificate_ref") or "").strip()
        dam_id = str(item.get("dam_id") or item.get("mother_id") or "").strip()
        sire_ref = str(
            item.get("sire_id")
            or item.get("sire_drone_yard")
            or item.get("drone_yard_id")
            or item.get("sire_ref")
            or ""
        ).strip()
        if generation < 1 or not queen_id or not record_ref or not (dam_id or sire_ref):
            continue
        links.append(
            {
                "generation": generation,
                "queen_id": queen_id,
                "dam_id": dam_id or None,
                "sire_ref": sire_ref or None,
                "record_ref": record_ref,
            }
        )
    return sorted(links, key=lambda link: (link["generation"], link["queen_id"]))


def _lineage_chain_consistent(links: Sequence[Mapping[str, Any]]) -> bool:
    """Continuous matrilineal chain: generation g>1 dam must be prior generation queen."""
    by_generation: dict[int, str] = {}
    for link in links:
        gen = int(link["generation"])
        if gen in by_generation:
            return False
        by_generation[gen] = str(link["queen_id"])
    generations = sorted(by_generation)
    if generations != list(range(min(generations), max(generations) + 1)):
        return False
    for link in links:
        gen = int(link["generation"])
        dam = link.get("dam_id")
        if gen > min(generations) and dam:
            expected = by_generation.get(gen - 1)
            if expected is not None and str(dam) != expected:
                return False
    return True


def evaluate_mite_recheck(
    raw: Any,
    lot_mite_load_pct: float,
    as_of_dt: datetime,
    policy: Mapping[str, Any],
) -> EvidenceEvaluation:
    """Verify the varroa-resistance re-inspection report and its assay thresholds."""
    checks: dict[str, Any] = {
        "mite_recheck_present": isinstance(raw, Mapping),
        "mite_recheck_verified": False,
        "mite_recheck_hash_present": False,
        "mite_recheck_hash_valid": False,
        "mite_recheck_age_days": None,
        "mite_load_pct": None,
        "mite_load_source": None,
        "mite_load_within_trial_cap": False,
        "vsh_score": None,
        "hygienic_removal_pct": None,
        "resistance_marker": None,
        "resistance_evidence_sufficient": False,
        "report_id": None,
        "lab": None,
        "method": None,
    }
    codes: list[str] = []
    satisfied: list[str] = []
    score = 0.0

    if not isinstance(raw, Mapping):
        if bool(policy.get("require_mite_recheck", True)):
            codes.append(CODE_MITE_MISSING)
        return EvidenceEvaluation(
            category="mite_recheck",
            complete=False,
            grade_a_strength=False,
            reason_codes=tuple(codes),
            satisfied_checks=(),
            checks=checks,
            score=0.0,
            normalized={},
        )

    report_id = str(raw.get("report_id") or raw.get("recheck_report_id") or "").strip()
    lab = str(raw.get("lab") or raw.get("laboratory") or raw.get("inspector") or "").strip()
    method = str(raw.get("method") or raw.get("assay_method") or "").strip()
    status = str(raw.get("verification_status") or raw.get("status") or "").strip().lower()
    tested_dt = _parse_optional_dt(raw.get("tested_at_utc") or raw.get("tested_at") or raw.get("sampled_at_utc"))
    sampled_dt = _parse_optional_dt(raw.get("sampled_at_utc") or raw.get("sampled_at"))
    checks["report_id"] = report_id or None
    checks["lab"] = lab or None
    checks["method"] = method or None

    identity_ok = bool(report_id) and bool(lab) and status in VERIFIED_STATUSES and tested_dt is not None
    checks["mite_recheck_verified"] = identity_ok
    if not identity_ok:
        codes.append(CODE_MITE_INVALID)
        if not report_id or not lab:
            checks["mite_invalid_reason"] = "missing report_id or accredited lab/inspector"
        elif status not in VERIFIED_STATUSES:
            checks["mite_invalid_reason"] = f"verification_status='{status}' is not verified"
        else:
            checks["mite_invalid_reason"] = "missing or malformed tested_at_utc"

    hash_present, hash_valid = verify_evidence_hash(raw, "report_hash")
    checks["mite_recheck_hash_present"] = hash_present
    checks["mite_recheck_hash_valid"] = hash_valid
    if bool(policy.get("require_hash_verification", True)):
        if not hash_present:
            codes.append(CODE_MITE_HASH_MISMATCH)
            checks["mite_hash_failure"] = "report_hash absent"
        elif not hash_valid:
            codes.append(CODE_MITE_HASH_MISMATCH)
            checks["mite_hash_failure"] = "canonical hash recomputation mismatch (possible tampering)"
        else:
            satisfied.append("mite_report_hash_verified")
            score += 0.15

    # Freshness window anchored at the order/decision business time (replay-stable).
    reference_dt = tested_dt or sampled_dt
    max_age_days = float(policy["mite_recheck_max_age_days"])
    if reference_dt is not None:
        age_days = (as_of_dt - reference_dt).total_seconds() / 86400.0
        checks["mite_recheck_age_days"] = round(age_days, 3)
        if age_days < -1.0:
            codes.append(CODE_MITE_FUTURE_DATED)
        elif age_days > max_age_days:
            codes.append(CODE_MITE_STALE)
            checks["mite_freshness_failure"] = f"recheck is {age_days:.1f}d old, limit {max_age_days:.0f}d"
        else:
            satisfied.append("mite_recheck_fresh")
            freshness_ratio = max(0.0, 1.0 - max(age_days, 0.0) / max(max_age_days, 1.0))
            score += 0.20 * freshness_ratio

    # Mite load: prefer the re-inspection value, fall back to the lot census value.
    raw_load = raw.get("varroa_mite_load_pct", raw.get("mite_load_pct"))
    if raw_load is None:
        mite_load = float(lot_mite_load_pct)
        load_source = "lot_census"
    else:
        mite_load = float(raw_load)
        load_source = "recheck_report"
    load_cap = float(policy["mite_recheck_max_load_pct"])
    load_ok = mite_load <= load_cap
    checks["mite_load_pct"] = round(mite_load, 4)
    checks["mite_load_source"] = load_source
    checks["mite_load_within_trial_cap"] = load_ok
    if not load_ok:
        codes.append(CODE_MITE_LOAD_EXCEEDS_CAP)
        checks["mite_load_failure"] = f"{mite_load:.2f}% > trial cap {load_cap:.2f}%"
    else:
        satisfied.append("mite_load_within_trial_cap")
        score += 0.25 * _clamp01(1.0 - mite_load / max(load_cap, 1e-9))

    vsh = _optional_unit_float(raw.get("vsh_score"))
    hygienic = _optional_percent(raw.get("hygienic_removal_pct"))
    resistance_certified = bool(raw.get("resistance_certified") or raw.get("resistance_claim_verified"))
    checks["vsh_score"] = vsh
    checks["hygienic_removal_pct"] = hygienic

    marker = None
    marker_ok = False
    vsh_ok = vsh is not None and vsh >= float(policy["min_vsh_score"])
    hyg_ok = hygienic is not None and hygienic >= float(policy["min_hygienic_removal_pct"])
    if vsh_ok:
        marker = "vsh_score"
        marker_ok = True
        score += 0.20 * _clamp01((vsh - float(policy["min_vsh_score"])) / max(1.0 - float(policy["min_vsh_score"]), 1e-9) + 0.5)
    if hyg_ok:
        marker = marker or "hygienic_removal_pct"
        marker_ok = True
        score += 0.20 * _clamp01((hygienic - float(policy["min_hygienic_removal_pct"])) / max(100.0 - float(policy["min_hygienic_removal_pct"]), 1e-9) + 0.5)
    if resistance_certified:
        marker = marker or "resistance_certificate"
        marker_ok = True
        checks["resistance_certificate_id"] = raw.get("resistance_certificate_id") or raw.get("resistance_evidence_id")
        score += 0.15
    checks["resistance_marker"] = marker
    checks["resistance_evidence_sufficient"] = marker_ok
    if not marker_ok:
        codes.append(CODE_RESISTANCE_INSUFFICIENT)
        checks["resistance_failure"] = (
            f"need vsh_score>={policy['min_vsh_score']} or hygienic_removal_pct>={policy['min_hygienic_removal_pct']} "
            "or a verified resistance certificate"
        )
    else:
        satisfied.append("resistance_assay_sufficient")

    if identity_ok:
        satisfied.append("mite_report_authority_verified")
        score += 0.10

    complete = not codes
    grade_a_strength = (
        complete
        and hash_valid
        and load_ok
        and (
            (vsh is not None and vsh >= 0.80)
            or (hygienic is not None and hygienic >= 90.0)
            or resistance_certified
        )
    )
    score = _clamp01(score)
    checks["mite_score_component"] = round(score, 6)
    return EvidenceEvaluation(
        category="mite_recheck",
        complete=complete,
        grade_a_strength=grade_a_strength,
        reason_codes=tuple(dict.fromkeys(codes)),
        satisfied_checks=tuple(satisfied),
        checks=checks,
        score=score,
        normalized={
            "report_id": report_id,
            "lab": lab,
            "method": method,
            "verification_status": status,
            "tested_at_utc": str(raw.get("tested_at_utc") or raw.get("sampled_at_utc") or ""),
            "mite_load_pct": mite_load,
            "vsh_score": vsh,
            "hygienic_removal_pct": hygienic,
            "resistance_marker": marker,
        },
    )


def _optional_unit_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not (0.0 <= num <= 1.0):
        return None
    return num


def _optional_percent(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not (0.0 <= num <= 100.0):
        return None
    return num


def add_days_utc(value: datetime, days: int) -> str:
    return (value + timedelta(days=days)).isoformat().replace("+00:00", "Z")
