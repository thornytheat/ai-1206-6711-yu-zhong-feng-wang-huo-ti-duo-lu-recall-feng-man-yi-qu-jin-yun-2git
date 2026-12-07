"""Order-invariant priority arbitration over varroa, heatwave, age, and transit bans."""

from __future__ import annotations

from datetime import datetime
from typing import Sequence

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy, EmbargoRuleSpec
from queen_bee_recall.apiary_req_lex.contracts import NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import RecalledQueenCandidate
from queen_bee_recall.core import parse_utc_timestamp
from queen_bee_recall.mite_zone_gate.contracts import (
    EmbargoGateReport,
    InterceptTicket,
    MatchedEmbargoRule,
)

_INTERCEPT_CODE_BY_TYPE = {
    "varroa_quarantine": "QBR_BLOCK_VARROA_QUARANTINE",
    "heatwave_embargo": "QBR_BLOCK_HEATWAVE_EMBARGO",
    "queen_age_limit": "QBR_BLOCK_QUEEN_AGE_LIMIT",
    "transit_duration_cap": "QBR_BLOCK_TRANSIT_CAP",
}


def _is_rule_active_at(rule: EmbargoRuleSpec, request_utc: datetime) -> bool:
    """Strict half-open UTC interval check: effective_start_utc <= t < effective_end_utc."""
    start_dt = parse_utc_timestamp(rule.effective_start_utc)
    end_dt = parse_utc_timestamp(rule.effective_end_utc)
    return start_dt <= request_utc < end_dt


def _evaluate_single_rule(
    rule: EmbargoRuleSpec,
    request: NormalizedBreederRequest,
    candidate: RecalledQueenCandidate,
    policy: ActiveEmbargoPolicy,
) -> MatchedEmbargoRule | None:
    lot = candidate.lot
    priority = int(policy.rule_precedence.get(rule.rule_type, rule.priority))

    if rule.rule_type == "varroa_quarantine":
        quarantine_regions = set(policy.varroa_quarantine_regions) | set(rule.regions)
        threshold_pct = min(policy.varroa_mite_load_threshold_pct, rule.threshold_value)
        if lot.yard_region in quarantine_regions or request.destination_region in quarantine_regions:
            return MatchedEmbargoRule(
                rule_id=rule.rule_id,
                rule_type="varroa_quarantine",
                priority=priority,
                reason_code="QBR_BLOCK_VARROA_QUARANTINE",
                detail=(
                    f"Varroa quarantine zone hit (yard={lot.yard_region}, dest={request.destination_region})"
                ),
            )
        if lot.varroa_mite_load_pct > threshold_pct:
            return MatchedEmbargoRule(
                rule_id=rule.rule_id,
                rule_type="varroa_quarantine",
                priority=priority,
                reason_code="QBR_BLOCK_VARROA_QUARANTINE",
                detail=f"Lot mite load {lot.varroa_mite_load_pct:.2f}% exceeds limit {threshold_pct:.2f}%",
            )
        return None

    if rule.rule_type == "heatwave_embargo":
        heat_regions = set(policy.heatwave_embargo_regions) | set(rule.regions)
        max_c = min(policy.heatwave_max_ambient_c, rule.threshold_value, lot.max_safe_temp_c)
        effective_temp = max(request.forecast_ambient_c, lot.yard_ambient_c)
        if (
            lot.yard_region in heat_regions
            or request.destination_region in heat_regions
            or effective_temp >= max_c
        ):
            return MatchedEmbargoRule(
                rule_id=rule.rule_id,
                rule_type="heatwave_embargo",
                priority=priority,
                reason_code="QBR_BLOCK_HEATWAVE_EMBARGO",
                detail=f"Thermal limit exceeded: temp={effective_temp:.1f}C >= limit={max_c:.1f}C",
            )
        return None

    if rule.rule_type == "queen_age_limit":
        age_cap = min(policy.max_queen_age_days, int(rule.threshold_value))
        if lot.queen_age_days > age_cap:
            return MatchedEmbargoRule(
                rule_id=rule.rule_id,
                rule_type="queen_age_limit",
                priority=priority,
                reason_code="QBR_BLOCK_QUEEN_AGE_LIMIT",
                detail=f"Queen post-mating age {lot.queen_age_days}d exceeds cap {age_cap}d",
            )
        return None

    if rule.rule_type == "transit_duration_cap":
        transit_cap = min(policy.max_transit_hours, rule.threshold_value, request.max_transit_hours)
        if lot.transit_base_hours > transit_cap:
            return MatchedEmbargoRule(
                rule_id=rule.rule_id,
                rule_type="transit_duration_cap",
                priority=priority,
                reason_code="QBR_BLOCK_TRANSIT_CAP",
                detail=f"Transit {lot.transit_base_hours:.1f}h exceeds cap {transit_cap:.1f}h",
            )
        return None

    return None


def arbitrate_embargo_gate(
    request: NormalizedBreederRequest,
    candidates: Sequence[RecalledQueenCandidate],
    policy: ActiveEmbargoPolicy,
    rules_override: Sequence[EmbargoRuleSpec] | None = None,
) -> EmbargoGateReport:
    """Evaluate all active embargo rules per candidate and arbitrate strictly by precedence."""
    if not candidates:
        return EmbargoGateReport(
            request_id=request.request_id,
            status_code="EMPTY_RECALL_POOL",
            policy_version=policy.version,
            config_hash=policy.config_hash,
            eligible_candidates=(),
            intercept_tickets=(),
            metadata={"reason": "No recalled candidates passed to embargo gate"},
        )

    req_utc = parse_utc_timestamp(request.request_time_utc)
    rules_to_eval = list(rules_override if rules_override is not None else policy.active_rules)

    eligible: list[RecalledQueenCandidate] = []
    tickets: list[InterceptTicket] = []

    for cand in candidates:
        matches: list[MatchedEmbargoRule] = []
        for rule in rules_to_eval:
            if not _is_rule_active_at(rule, req_utc):
                continue
            hit = _evaluate_single_rule(rule, request, cand, policy)
            if hit is not None:
                matches.append(hit)

        if not matches:
            eligible.append(cand)
            continue

        # Order-invariant priority arbitration: highest priority wins, deterministic rule_id tie-break
        matches.sort(key=lambda m: (-m.priority, m.rule_id))
        winner = matches[0]
        tickets.append(
            InterceptTicket(
                ticket_id=f"TKT-{request.request_id}-{cand.lot.lot_id}",
                request_id=request.request_id,
                lot_id=cand.lot.lot_id,
                yard_region=cand.lot.yard_region,
                destination_region=request.destination_region,
                primary_rule_type=winner.rule_type,
                primary_rule_id=winner.rule_id,
                primary_priority=winner.priority,
                intercept_code=_INTERCEPT_CODE_BY_TYPE.get(winner.rule_type, "QBR_BLOCK_DEFAULT"),
                matched_rules=tuple(matches),
                policy_version=policy.version,
                config_hash=policy.config_hash,
            )
        )

    status = "OK" if eligible else "ALL_LOTS_EMBARGOED"
    return EmbargoGateReport(
        request_id=request.request_id,
        status_code=status,
        policy_version=policy.version,
        config_hash=policy.config_hash,
        eligible_candidates=tuple(eligible),
        intercept_tickets=tuple(tickets),
        metadata={"evaluated_rules": len(rules_to_eval)},
    )
