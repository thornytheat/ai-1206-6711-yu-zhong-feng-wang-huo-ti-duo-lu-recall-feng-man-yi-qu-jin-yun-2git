"""Pure adjudication pipeline for cold-start replenishment orders.

Pipeline per order (all deterministic and replay-stable):

1. Validate the standard breeder request fields and every cold-start yard lot.
2. Run the shared priority-ordered embargo arbiter so quarantine/heat/age/transit
   bans are applied exactly as on the normal recall path. Embargo-hit yards are
   hard-excluded from the release pool *before* any trial quota is granted, even
   when their evidence bundle is perfect.
3. Verify pedigree and mite re-inspection evidence; incomplete/unverifiable
   bundles are rejected with stable reason codes.
4. Grade fully-evidenced yards (A/B), derive per-yard trial quota caps and
   validity windows from the versioned trial policy.
5. Allocate the order target across approved yards with deterministic,
   input-order-invariant cap-aware greedy filling (best evidence first), which
   maximizes shipped cages: ``sum(allocated) == min(target, sum(caps), order_cap)``.
6. Assemble the immutable :class:`ColdTrialOrderDocument` with content hash and
   reservation records. Persistence/idempotency lives in the ledger/service layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy
from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot, NormalizedBreederRequest
from queen_bee_recall.apiary_req_lex.lex_validator import parse_breeding_lot_record
from queen_bee_recall.breeder_tri_hit.contracts import PathScoreDiagnostic, RecalledQueenCandidate
from queen_bee_recall.core import ApiaryValidationError, compute_config_hash, parse_utc_timestamp
from queen_bee_recall.cold_start_trial.contracts import (
    CODE_EMBARGO_ZONE,
    CODE_MISSING_YARDS,
    CODE_ZERO_STOCK,
    DECISION_EMBARGO_EXCLUDED,
    DECISION_REJECTED,
    DECISION_TRIAL_APPROVED,
    DOCUMENT_TYPE_TRIAL_ORDER,
    GRADE_A,
    GRADE_B,
    ISSUE_KIND_INITIAL,
    RESERVATION_STATUS_RESERVED,
    STATUS_COLD_TRIAL_EMPTY_POOL,
    STATUS_COLD_TRIAL_NO_SHIPMENT,
    STATUS_TRIAL_ORDER_ISSUED,
    ColdTrialOrderDocument,
    YardDecision,
)
from queen_bee_recall.cold_start_trial.evidence import add_days_utc, evaluate_mite_recheck, evaluate_pedigree
from queen_bee_recall.mite_zone_gate.embargo_arbiter import arbitrate_embargo_gate

COLD_PAYLOAD_KEYS = ("cold_start_yards", "cold_start_apiaries", "candidate_yards", "trial_yards")
COLD_ORDER_KINDS = {"cold_start_replenishment", "cold_start_trial", "cold_start"}


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def is_cold_start_payload(payload: Any) -> bool:
    """Detect a replenishment payload that should enter the cold-start trial flow."""
    if not isinstance(payload, Mapping):
        return False
    if any(key in payload for key in COLD_PAYLOAD_KEYS):
        return True
    kind = str(payload.get("order_type") or payload.get("kind") or payload.get("order_kind") or "").strip().lower()
    return kind in COLD_ORDER_KINDS


@dataclass(frozen=True)
class ColdStartYardInput:
    yard_id: str
    lot: BreedingQueenLot
    record: Mapping[str, Any]
    mailing_history_count: int


@dataclass(frozen=True)
class ColdStartOrderInput:
    order_id: str
    operator: str
    request: NormalizedBreederRequest
    yards: tuple[ColdStartYardInput, ...]
    raw_payload: Mapping[str, Any]


def parse_cold_start_order_payload(
    payload: Mapping[str, Any],
    request_parser: Any,
) -> ColdStartOrderInput:
    """Validate and normalize a cold-start replenishment order payload."""
    if not isinstance(payload, Mapping):
        raise ApiaryValidationError("QBR_MALFORMED_JSON", "Cold-trial order payload must be a JSON object", {})

    request = request_parser.parse_request(payload)

    order_id = str(
        payload.get("order_id")
        or payload.get("supplement_order_id")
        or payload.get("replenishment_order_id")
        or request.request_id
    ).strip()
    if not order_id:
        raise ApiaryValidationError("QBR_INVALID_ORDER_ID", "order_id must be a non-empty string", {})

    operator = str(payload.get("operator") or payload.get("intake_operator") or "breeding-recall-intake").strip() or "breeding-recall-intake"

    yards_raw: Any = None
    used_key: str | None = None
    for key in COLD_PAYLOAD_KEYS:
        if key in payload:
            yards_raw = payload[key]
            used_key = key
            break
    if yards_raw is None:
        raise ApiaryValidationError(
            CODE_MISSING_YARDS,
            "Cold-start order requires a non-empty 'cold_start_yards' list",
            {"expected_keys": list(COLD_PAYLOAD_KEYS)},
        )
    if not isinstance(yards_raw, Sequence) or isinstance(yards_raw, (str, bytes)):
        raise ApiaryValidationError(
            "QBR_CS_INVALID_YARDS_LIST",
            f"'{used_key}' must be a list of cold-start yard records",
            {"field": used_key},
        )

    yards: list[ColdStartYardInput] = []
    seen_lot_ids: set[str] = set()
    for index, record in enumerate(yards_raw):
        if not isinstance(record, Mapping):
            raise ApiaryValidationError(
                "QBR_CS_INVALID_YARD_RECORD",
                f"cold_start_yards[{index}] must be a JSON object",
                {"index": index},
            )
        lot = parse_breeding_lot_record(record)
        if lot.lot_id in seen_lot_ids:
            raise ApiaryValidationError(
                "QBR_DUPLICATE_LOT_ID",
                f"Duplicate cold-start lot_id '{lot.lot_id}' in order {order_id}",
                {"lot_id": lot.lot_id},
            )
        seen_lot_ids.add(lot.lot_id)
        yard_id = str(record.get("yard_id") or record.get("apiary_id") or f"YARD-{lot.lot_id}").strip()
        hist_raw = record.get("mailing_history_count", record.get("shipping_history_count", 0))
        if isinstance(hist_raw, bool) or not isinstance(hist_raw, int) or hist_raw < 0:
            raise ApiaryValidationError(
                "QBR_CS_INVALID_HISTORY_COUNT",
                f"lot '{lot.lot_id}' mailing_history_count must be a non-negative integer",
                {"lot_id": lot.lot_id, "value": hist_raw},
            )
        yards.append(
            ColdStartYardInput(
                yard_id=yard_id or f"YARD-{lot.lot_id}",
                lot=lot,
                record=record,
                mailing_history_count=hist_raw,
            )
        )

    return ColdStartOrderInput(
        order_id=order_id,
        operator=operator,
        request=request,
        yards=tuple(yards),
        raw_payload=payload,
    )


def _zero_diagnostics() -> PathScoreDiagnostic:
    return PathScoreDiagnostic(
        trait_bm25_raw=0.0,
        climate_cosine_raw=0.0,
        transit_proximity_raw=0.0,
        trait_rank=0,
        climate_rank=0,
        transit_rank=0,
        rrf_score=0.0,
        quantile_fused_score=0.0,
    )


def _candidate_for_lot(lot: BreedingQueenLot) -> RecalledQueenCandidate:
    return RecalledQueenCandidate(lot=lot, fused_score=0.0, fusion_rank=0, diagnostics=_zero_diagnostics())


def _grade_and_cap(
    pedigree_eval: Any,
    mite_eval: Any,
    lot: BreedingQueenLot,
    policy: Mapping[str, Any],
) -> tuple[str | None, int, float, tuple[str, ...]]:
    """Return ``(grade, quota_cap, evidence_score, positive_basis_codes)`` for an evidence-complete yard."""
    score = round(0.5 * pedigree_eval.score + 0.5 * mite_eval.score, 6)
    grade_a = (
        pedigree_eval.grade_a_strength
        and mite_eval.grade_a_strength
        and score >= float(policy["grade_a_min_evidence_score"])
    )
    if grade_a:
        grade = GRADE_A
        quota = int(policy["grade_a_quota_per_yard"])
    else:
        grade = GRADE_B
        quota = int(policy["grade_b_quota_per_yard"])
    cap = max(0, min(quota, int(policy["max_trial_cages_per_yard"]), max(0, lot.available_cages)))
    basis = tuple(
        dict.fromkeys(
            [
                "evidence_complete",
                *pedigree_eval.satisfied_checks,
                *mite_eval.satisfied_checks,
                f"trial_grade_{grade.lower()}",
            ]
        )
    )
    return grade, cap, score, basis


def allocate_trial_cages(
    approved: Sequence[Mapping[str, Any]],
    target_queens: int,
    order_cap: int,
) -> dict[str, int]:
    """Deterministic cap-aware greedy allocation invariant to input ordering.

    ``approved`` items must contain ``lot_id``, ``grade`` (A/B), ``evidence_score``
    and ``trial_quota_cap``. Higher evidence grade/score is served first when demand
    is scarce; caps are always respected and total allocation is maximized.
    """
    if isinstance(target_queens, bool) or not isinstance(target_queens, int) or target_queens <= 0:
        raise ApiaryValidationError("QBR_INVALID_TARGET_QUEENS", "target_queens must be a positive integer", {})

    total_cap = sum(int(item["trial_quota_cap"]) for item in approved)
    demand = min(target_queens, total_cap, max(0, order_cap))
    rank = {GRADE_A: 0, GRADE_B: 1}
    ordered = sorted(
        approved,
        key=lambda item: (
            rank.get(str(item.get("grade")), 9),
            -float(item.get("evidence_score", 0.0)),
            str(item["lot_id"]),
        ),
    )
    allocation: dict[str, int] = {str(item["lot_id"]): 0 for item in approved}
    remaining = demand
    for item in ordered:
        if remaining <= 0:
            break
        lot_id = str(item["lot_id"])
        give = min(int(item["trial_quota_cap"]), remaining)
        allocation[lot_id] = give
        remaining -= give
    allocated_sum = sum(allocation.values())
    if allocated_sum != demand:
        raise ApiaryPersistenceConservationError(
            "QBR_CS_ALLOCATION_CONSERVATION_FAILED",
            f"Trial allocation sum {allocated_sum} != demand {demand}",
            {"allocation": allocation, "demand": demand},
        )
    for item in approved:
        lid = str(item["lot_id"])
        if allocation[lid] > int(item["trial_quota_cap"]):
            raise ApiaryPersistenceConservationError(
                "QBR_CS_QUOTA_CAP_EXCEEDED",
                f"Allocation for {lid} exceeds trial quota cap",
                {"lot_id": lid, "allocated": allocation[lid], "cap": item["trial_quota_cap"]},
            )
    return allocation


class ApiaryPersistenceConservationError(ApiaryValidationError):
    """Internal invariant violation in trial quota allocation."""


def adjudicate_cold_start_order(
    order_input: ColdStartOrderInput,
    trial_policy: Mapping[str, Any],
    embargo_policy: ActiveEmbargoPolicy,
    *,
    issued_at_utc: str | None = None,
    revision: int = 1,
    issue_kind: str = ISSUE_KIND_INITIAL,
    reissue_of_document_id: str | None = None,
    reissue_reason: str | None = None,
    reissue_operator: str | None = None,
    reissued_at_utc: str | None = None,
) -> ColdTrialOrderDocument:
    """Run the full evidence/embargo/quota decision and build the result document."""
    req = order_input.request
    anchor_dt = parse_utc_timestamp(req.request_time_utc)
    issued_str = issued_at_utc or _utc_now_str()
    order_id = order_input.order_id
    document_id = f"CTD-{order_id}-R{revision}"

    # --- Shared embargo arbitration (hard release-pool gate) -----------------
    gate_report = arbitrate_embargo_gate(
        request=req,
        candidates=tuple(_candidate_for_lot(yard.lot) for yard in order_input.yards),
        policy=embargo_policy,
    )
    ticket_by_lot = {ticket.lot_id: ticket for ticket in gate_report.intercept_tickets}

    # --- Evidence evaluation for every yard ---------------------------------
    intermediate: list[dict[str, Any]] = []
    for yard in order_input.yards:
        pedigree_eval = evaluate_pedigree(yard.record.get("pedigree_evidence"), anchor_dt, trial_policy)
        mite_eval = evaluate_mite_recheck(
            yard.record.get("mite_recheck_evidence"),
            yard.lot.varroa_mite_load_pct,
            anchor_dt,
            trial_policy,
        )
        ticket = ticket_by_lot.get(yard.lot.lot_id)
        intermediate.append(
            {
                "yard": yard,
                "pedigree": pedigree_eval,
                "mite": mite_eval,
                "ticket": ticket,
            }
        )

    # --- Decide per yard -----------------------------------------------------
    approved_specs: list[dict[str, Any]] = []
    decision_kwargs: list[dict[str, Any]] = []
    for item in intermediate:
        yard: ColdStartYardInput = item["yard"]
        lot = yard.lot
        pedigree_eval = item["pedigree"]
        mite_eval = item["mite"]
        ticket = item["ticket"]
        evidence_checks = {
            **{f"pedigree.{k}": v for k, v in pedigree_eval.checks.items()},
            **{f"mite_recheck.{k}": v for k, v in mite_eval.checks.items()},
            "embargo_clear": ticket is None,
        }
        base = {
            "lot_id": lot.lot_id,
            "yard_id": yard.yard_id,
            "yard_name": lot.yard_name,
            "yard_region": lot.yard_region,
            "subspecies": lot.subspecies,
            "mating_line": lot.mating_line,
            "mailing_history_count": yard.mailing_history_count,
            "evidence_checks": evidence_checks,
        }

        if ticket is not None:
            codes = [CODE_EMBARGO_ZONE, ticket.intercept_code]
            decision_kwargs.append(
                {
                    **base,
                    "decision": DECISION_EMBARGO_EXCLUDED,
                    "grade": None,
                    "evidence_score": round(0.5 * pedigree_eval.score + 0.5 * mite_eval.score, 6),
                    "reason_codes": tuple(dict.fromkeys(codes)),
                    "satisfied_checks": tuple(
                        [*pedigree_eval.satisfied_checks, *mite_eval.satisfied_checks]
                    ),
                    "trial_quota_cap": 0,
                    "allocated_cages": 0,
                    "trial_valid_from_utc": None,
                    "trial_valid_until_utc": None,
                    "reservation_id": None,
                    "embargo_ticket": ticket.to_dict(),
                    "labels": ("EMBARGO_BLOCKED", "NOT_IN_RELEASE_POOL"),
                }
            )
            continue

        evidence_codes = [*pedigree_eval.reason_codes, *mite_eval.reason_codes]
        if evidence_codes:
            decision_kwargs.append(
                {
                    **base,
                    "decision": DECISION_REJECTED,
                    "grade": None,
                    "evidence_score": round(0.5 * pedigree_eval.score + 0.5 * mite_eval.score, 6),
                    "reason_codes": tuple(dict.fromkeys(evidence_codes)),
                    "satisfied_checks": tuple(
                        [*pedigree_eval.satisfied_checks, *mite_eval.satisfied_checks]
                    ),
                    "trial_quota_cap": 0,
                    "allocated_cages": 0,
                    "trial_valid_from_utc": None,
                    "trial_valid_until_utc": None,
                    "reservation_id": None,
                    "embargo_ticket": None,
                    "labels": ("EVIDENCE_INCOMPLETE", "COLD_START_REJECTED"),
                }
            )
            continue

        grade, cap, score, basis = _grade_and_cap(pedigree_eval, mite_eval, lot, trial_policy)
        if lot.available_cages <= 0 or cap <= 0:
            decision_kwargs.append(
                {
                    **base,
                    "decision": DECISION_REJECTED,
                    "grade": grade,
                    "evidence_score": score,
                    "reason_codes": (CODE_ZERO_STOCK,),
                    "satisfied_checks": basis,
                    "trial_quota_cap": 0,
                    "allocated_cages": 0,
                    "trial_valid_from_utc": None,
                    "trial_valid_until_utc": None,
                    "reservation_id": None,
                    "embargo_ticket": None,
                    "labels": ("ZERO_AVAILABLE_CAGES",),
                }
            )
            continue

        approved_specs.append(
            {
                "lot_id": lot.lot_id,
                "grade": grade,
                "evidence_score": score,
                "trial_quota_cap": cap,
                "validity_days": int(
                    trial_policy["grade_a_validity_days"] if grade == GRADE_A else trial_policy["grade_b_validity_days"]
                ),
                "decision_base": base,
                "basis": basis,
            }
        )

    # --- Deterministic max-fill allocation -----------------------------------
    allocation = allocate_trial_cages(
        approved_specs,
        target_queens=req.target_queens,
        order_cap=int(trial_policy["max_trial_cages_per_order"]),
    )

    reservations: list[dict[str, Any]] = []
    decisions: list[YardDecision] = []
    for spec in approved_specs:
        lot_id = spec["lot_id"]
        allocated = int(allocation[lot_id])
        cap = int(spec["trial_quota_cap"])
        grade = str(spec["grade"])
        valid_until = add_days_utc(anchor_dt, int(spec["validity_days"]))
        reservation_id = f"RES-{order_id}-{lot_id}" if allocated > 0 else None
        if allocated > 0:
            reservations.append(
                {
                    "reservation_id": f"RES-{order_id}-{lot_id}",
                    "order_id": order_id,
                    "document_id": document_id,
                    "revision": revision,
                    "lot_id": lot_id,
                    "yard_id": spec["decision_base"]["yard_id"],
                    "reserved_cages": allocated,
                    "reservation_key": f"{order_id}|{lot_id}",
                    "status": RESERVATION_STATUS_RESERVED,
                    "created_at_utc": issued_str,
                }
            )
        decisions.append(
            YardDecision(
                **spec["decision_base"],
                decision=DECISION_TRIAL_APPROVED,
                grade=grade,
                evidence_score=float(spec["evidence_score"]),
                reason_codes=(),
                satisfied_checks=tuple(spec["basis"]),
                trial_quota_cap=cap,
                allocated_cages=allocated,
                trial_valid_from_utc=req.request_time_utc,
                trial_valid_until_utc=valid_until,
                reservation_id=reservation_id,
                embargo_ticket=None,
                labels=(
                    "COLD_START",
                    "TRIAL_ONLY",
                    "EVIDENCE_VERIFIED",
                    f"TRIAL_GRADE_{grade}",
                    "SHIPMENT_WITHIN_VALIDITY_WINDOW",
                ),
            )
        )

    # Rejected / embargo decisions were appended in input order above; merge and
    # sort all decisions by lot_id so document content is permutation-invariant.
    for kwargs in decision_kwargs:
        decisions.append(YardDecision(**kwargs))
    decisions = tuple(sorted(decisions, key=lambda d: d.lot_id))
    reservations = tuple(sorted(reservations, key=lambda r: r["lot_id"]))

    allocated_total = sum(d.allocated_cages for d in decisions)
    approved_count = sum(1 for d in decisions if d.decision == DECISION_TRIAL_APPROVED)
    rejected_count = sum(1 for d in decisions if d.decision == DECISION_REJECTED)
    embargo_count = sum(1 for d in decisions if d.decision == DECISION_EMBARGO_EXCLUDED)
    cap_total = sum(d.trial_quota_cap for d in decisions if d.decision == DECISION_TRIAL_APPROVED)

    if len(order_input.yards) == 0:
        status_code = STATUS_COLD_TRIAL_EMPTY_POOL
        shippable = False
    elif allocated_total > 0:
        status_code = STATUS_TRIAL_ORDER_ISSUED
        shippable = True
    else:
        status_code = STATUS_COLD_TRIAL_NO_SHIPMENT
        shippable = False

    order_snapshot = {
        **req.to_dict(),
        "order_id": order_id,
        "order_type": "cold_start_replenishment",
        "operator": order_input.operator,
        "cold_start_yard_count": len(order_input.yards),
    }
    acceptance_notice = {
        "entry": "breeding_recall_supplement_intake",
        "document_type": DOCUMENT_TYPE_TRIAL_ORDER,
        "order_kind": "cold_start_replenishment",
        "pool_profile": "cold_start_apiaries_without_mailing_history",
        "supplier_class": "COLD_START_TRIAL",
        "historical_mailing_basis": False,
        "must_not_treat_as_established_history": True,
        "acceptance_basis": "VERIFIABLE_PEDIGREE_CERTIFICATE_AND_VARROA_RECHECK_EVIDENCE",
        "trial_only": True,
        "downstream_instruction": (
            "下游只能按本结果单中 TRIAL_APPROVED 行的 trial_quota_cap 与 "
            "trial_valid_until_utc 接收试单批次；这些场无邮寄历史，不得登记为"
            "有历史依据的常规供应场；REJECTED 与 EMBARGO_EXCLUDED 批次不得进入"
            "放行池或发运笼位。"
        ),
        "cage_occupancy_rule": "Each order occupies cages exactly once via reservation_key=order_id|lot_id; retries replay this document.",
    }
    totals = {
        "candidate_yard_count": len(order_input.yards),
        "approved_count": approved_count,
        "rejected_count": rejected_count,
        "embargo_excluded_count": embargo_count,
        "target_queens": req.target_queens,
        "approved_quota_cap_total": cap_total,
        "order_policy_cap": int(trial_policy["max_trial_cages_per_order"]),
        "allocated_total_cages": allocated_total,
        "reserved_total_cages": sum(int(r["reserved_cages"]) for r in reservations),
        "fulfillment_ratio": round(allocated_total / req.target_queens, 6) if req.target_queens else 0.0,
        "fully_filled": allocated_total >= req.target_queens,
        "embargo_gate_status": gate_report.status_code,
        "evaluated_embargo_rules": int(gate_report.metadata.get("evaluated_rules", 0)),
    }

    payload_hash = compute_config_hash(dict(order_input.raw_payload))
    doc = ColdTrialOrderDocument(
        document_id=document_id,
        order_id=order_id,
        revision=revision,
        issue_kind=issue_kind,
        status_code=status_code,
        shippable=shippable,
        order_snapshot=order_snapshot,
        decision_time_utc=req.request_time_utc,
        issued_at_utc=issued_str,
        operator=order_input.operator,
        payload_hash=payload_hash,
        content_hash="",
        embargo_policy_version=embargo_policy.version,
        embargo_config_hash=embargo_policy.config_hash,
        embargo_policy_snapshot=embargo_policy.to_dict(),
        trial_policy_version=int(trial_policy["policy_version"]),
        trial_rule_hash=compute_config_hash(dict(trial_policy)),
        trial_policy_snapshot=dict(trial_policy),
        acceptance_notice=acceptance_notice,
        totals=totals,
        decisions=decisions,
        reservations=reservations,
        reissue_of_document_id=reissue_of_document_id,
        reissue_reason=reissue_reason,
        reissue_operator=reissue_operator,
        reissued_at_utc=reissued_at_utc,
    )
    content_hash = compute_config_hash(doc.business_content())
    object.__setattr__(doc, "content_hash", content_hash)
    return doc
