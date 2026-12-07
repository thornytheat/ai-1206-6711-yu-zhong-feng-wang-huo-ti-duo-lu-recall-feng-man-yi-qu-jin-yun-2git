"""Shifted LogSumExp, Decimal softmax unity, clipped IPS, ECE, and energy OOD rejection."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy
from queen_bee_recall.apiary_req_lex.contracts import NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import RecalledQueenCandidate
from queen_bee_recall.core import ApiaryOodRejectionError, ApiaryValidationError
from queen_bee_recall.queen_debias_cal.contracts import (
    CalibratedQueenCandidate,
    CalibrationEceReport,
    DebiasedQueenPool,
)

_DECIMAL_PREC = 60
_QUANT_SCALE = Decimal("1e-28")


def shifted_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) safely without overflow or underflow."""
    if not logits:
        raise ApiaryValidationError("QBR_EMPTY_LOGITS", "Cannot compute LogSumExp of empty logits", {})
    for val in logits:
        if not math.isfinite(val):
            raise ApiaryValidationError("QBR_NON_FINITE_LOGIT", "Logits must be finite floats", {"logit": val})
    max_val = max(logits)
    sum_exp = sum(math.exp(x - max_val) for x in logits)
    return max_val + math.log(sum_exp)


def shifted_softmax_decimal(logits: Sequence[float], temperature: float = 1.0) -> tuple[list[float], list[Decimal]]:
    """Compute numerically stable probabilities whose Decimal sum equals exactly 1."""
    if not logits:
        raise ApiaryValidationError("QBR_EMPTY_LOGITS", "Cannot compute softmax of empty logits", {})
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ApiaryValidationError("QBR_INVALID_TEMPERATURE", "temperature must be finite and > 0", {})

    scaled = [float(x) / float(temperature) for x in logits]
    for val in scaled:
        if not math.isfinite(val):
            raise ApiaryValidationError("QBR_NON_FINITE_LOGIT", "Scaled logits must be finite", {"logit": val})

    max_float = max(scaled)
    float_exps = [math.exp(x - max_float) for x in scaled]
    float_sum = sum(float_exps)
    float_probs = [e / float_sum for e in float_exps]

    with localcontext() as ctx:
        ctx.prec = _DECIMAL_PREC
        dec_scaled = [Decimal(str(x)) for x in scaled]
        max_dec = max(dec_scaled)
        dec_exps = [(d - max_dec).exp() for d in dec_scaled]
        dec_total = sum(dec_exps)
        raw_probs = [(d / dec_total).quantize(_QUANT_SCALE) for d in dec_exps]
        argmax_idx = max(range(len(raw_probs)), key=lambda idx: raw_probs[idx])
        residual = Decimal("1") - sum(raw_probs)
        raw_probs[argmax_idx] = raw_probs[argmax_idx] + residual

    return float_probs, raw_probs


def compute_expected_calibration_error(
    prob_rows: Sequence[Sequence[float]],
    labels: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute multi-class top-1 Expected Calibration Error (ECE)."""
    if not prob_rows or len(prob_rows) != len(labels):
        raise ApiaryValidationError(
            "QBR_INVALID_ECE_INPUT",
            "prob_rows and labels must be non-empty and equal length",
            {},
        )
    bins = max(2, int(num_bins))
    total = len(prob_rows)
    ece = 0.0
    for b_idx in range(bins):
        low = b_idx / bins
        high = (b_idx + 1) / bins
        in_bin: list[tuple[float, float]] = []
        for probs, label in zip(prob_rows, labels):
            top_idx = max(range(len(probs)), key=lambda i: probs[i])
            conf = float(probs[top_idx])
            if (b_idx == 0 and low <= conf <= high) or (b_idx > 0 and low < conf <= high):
                acc = 1.0 if top_idx == label else 0.0
                in_bin.append((conf, acc))
        if in_bin:
            avg_conf = sum(c for c, _ in in_bin) / len(in_bin)
            avg_acc = sum(a for _, a in in_bin) / len(in_bin)
            ece += (len(in_bin) / total) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature_scale(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    num_bins: int = 10,
) -> CalibrationEceReport:
    """Search optimal temperature minimizing NLL on validation logits and compare ECE."""
    if not logits_batch or len(logits_batch) != len(labels):
        raise ApiaryValidationError(
            "QBR_INVALID_CALIBRATION_BATCH",
            "logits_batch and labels must be non-empty and equal length",
            {},
        )

    def _eval_at_temp(temp: float) -> tuple[float, float]:
        probs_list: list[list[float]] = []
        nll = 0.0
        for row, lbl in zip(logits_batch, labels):
            probs, _ = shifted_softmax_decimal(row, temperature=temp)
            probs_list.append(probs)
            p_true = max(1e-15, probs[lbl])
            nll -= math.log(p_true)
        ece = compute_expected_calibration_error(probs_list, labels, num_bins=num_bins)
        return ece, nll / len(logits_batch)

    uncal_ece, uncal_nll = _eval_at_temp(1.0)
    best_temp = 1.0
    best_nll = uncal_nll
    best_ece = uncal_ece

    for step in range(50, 401, 5):
        cand_t = step / 100.0
        cand_ece, cand_nll = _eval_at_temp(cand_t)
        if cand_nll < best_nll:
            best_nll = cand_nll
            best_temp = cand_t
            best_ece = cand_ece

    return CalibrationEceReport(
        uncalibrated_ece=uncal_ece,
        calibrated_ece=best_ece,
        fitted_temperature=best_temp,
        uncalibrated_nll=uncal_nll,
        calibrated_nll=best_nll,
        num_samples=len(logits_batch),
        num_bins=max(2, int(num_bins)),
    )


def debias_and_calibrate_pool(
    request: NormalizedBreederRequest,
    candidates: Sequence[RecalledQueenCandidate],
    policy: ActiveEmbargoPolicy,
    recall_config: Mapping[str, Any] | None = None,
    strict_ood: bool = False,
) -> DebiasedQueenPool:
    """Apply clipped IPS position debiasing, Helmholtz OOD energy check, and Decimal softmax."""
    cfg = dict(recall_config or {})
    vocab = {str(w).strip().lower() for w in cfg.get("domain_vocabulary", ())}
    if vocab:
        in_vocab_hits = sum(1 for tok in request.trait_tokens if tok in vocab)
        domain_ratio = in_vocab_hits / max(1, len(request.trait_tokens))
    else:
        domain_ratio = 1.0

    min_domain_ratio = float(cfg.get("min_domain_token_ratio", 0.25))
    ips_floor = float(policy.ips_propensity_floor)
    ips_max_weight = float(cfg.get("ips_max_weight", 20.0))
    temperature = float(policy.temperature_scale)
    logit_scale = float(cfg.get("logit_scale", 4.5))
    energy_threshold = float(policy.energy_ood_threshold)

    if not candidates:
        return DebiasedQueenPool(
            request_id=request.request_id,
            status_code="EMPTY_ELIGIBLE_POOL",
            config_hash=policy.config_hash,
            ood_rejected=(domain_ratio < min_domain_ratio),
            ood_reason_code="QBR_OOD_QUERY_REJECTED" if domain_ratio < min_domain_ratio else "",
            free_energy=0.0,
            domain_token_ratio=domain_ratio,
            temperature_scale=temperature,
            ips_propensity_floor=ips_floor,
            decimal_probability_sum="0",
            candidates=(),
            metadata={"reason": "No eligible candidates after embargo gate"},
        )

    ips_items: list[tuple[RecalledQueenCandidate, float, float, float]] = []
    for cand in candidates:
        clipped_prop = max(ips_floor, min(1.0, cand.lot.historical_propensity))
        raw_ips = min(ips_max_weight, 1.0 / clipped_prop)
        # Normalize IPS boost softly via log1p so tail high-quality lots lift cleanly without variance blow-up
        ips_factor = 1.0 + 0.35 * math.log1p(raw_ips - 1.0)
        quality_signal = 0.55 * cand.lot.base_quality_prior + 0.45 * cand.lot.historical_acceptance_rate
        # Add domain token alignment multiplier so non-apiary zero-match queries have high Helmholtz free energy
        lexical_overlap = len(set(request.trait_tokens) & set(cand.lot.trait_tokens)) / max(1, len(request.trait_tokens))
        debiased_logit = logit_scale * (
            (0.45 * cand.diagnostics.quantile_fused_score + 0.55 * quality_signal) * ips_factor * (0.25 + 0.75 * lexical_overlap)
        )
        ips_items.append((cand, clipped_prop, raw_ips, debiased_logit))

    raw_logits = [item[3] for item in ips_items]
    scaled_logits = [x / temperature for x in raw_logits]
    lse_scaled = shifted_logsumexp(scaled_logits)
    free_energy = -temperature * lse_scaled

    ood_reason = ""
    if domain_ratio < min_domain_ratio:
        ood_reason = "QBR_OOD_QUERY_REJECTED"
    elif free_energy > energy_threshold:
        ood_reason = "QBR_OOD_QUERY_REJECTED"

    if ood_reason:
        if strict_ood:
            raise ApiaryOodRejectionError(
                "QBR_OOD_QUERY_REJECTED",
                f"Query '{request.request_id}' rejected by Helmholtz energy / domain coverage guard",
                {
                    "request_id": request.request_id,
                    "free_energy": round(free_energy, 6),
                    "energy_ood_threshold": energy_threshold,
                    "domain_token_ratio": round(domain_ratio, 6),
                    "min_domain_token_ratio": min_domain_ratio,
                },
            )
        return DebiasedQueenPool(
            request_id=request.request_id,
            status_code="OOD_REJECTED",
            config_hash=policy.config_hash,
            ood_rejected=True,
            ood_reason_code=ood_reason,
            free_energy=free_energy,
            domain_token_ratio=domain_ratio,
            temperature_scale=temperature,
            ips_propensity_floor=ips_floor,
            decimal_probability_sum="0",
            candidates=(),
            metadata={
                "energy_ood_threshold": energy_threshold,
                "min_domain_token_ratio": min_domain_ratio,
            },
        )

    float_probs, dec_probs = shifted_softmax_decimal(raw_logits, temperature=temperature)
    combined: list[CalibratedQueenCandidate] = []
    for idx, (cand, clipped_prop, raw_ips, debiased_logit) in enumerate(ips_items):
        combined.append(
            CalibratedQueenCandidate(
                lot=cand.lot,
                fused_score=cand.fused_score,
                clipped_propensity=clipped_prop,
                ips_weight=raw_ips,
                debiased_logit=debiased_logit,
                calibrated_logit=scaled_logits[idx],
                probability_float=float_probs[idx],
                probability_decimal=dec_probs[idx],
                final_rank=0,
            )
        )

    combined.sort(key=lambda c: (-c.probability_decimal, -c.calibrated_logit, c.lot.lot_id))
    ranked = tuple(
        CalibratedQueenCandidate(
            lot=item.lot,
            fused_score=item.fused_score,
            clipped_propensity=item.clipped_propensity,
            ips_weight=item.ips_weight,
            debiased_logit=item.debiased_logit,
            calibrated_logit=item.calibrated_logit,
            probability_float=item.probability_float,
            probability_decimal=item.probability_decimal,
            final_rank=idx + 1,
        )
        for idx, item in enumerate(combined)
    )
    dec_sum_str = str(sum(c.probability_decimal for c in ranked))
    return DebiasedQueenPool(
        request_id=request.request_id,
        status_code="OK",
        config_hash=policy.config_hash,
        ood_rejected=False,
        ood_reason_code="",
        free_energy=free_energy,
        domain_token_ratio=domain_ratio,
        temperature_scale=temperature,
        ips_propensity_floor=ips_floor,
        decimal_probability_sum=dec_sum_str,
        candidates=ranked,
        metadata={"energy_ood_threshold": energy_threshold, "ips_max_weight": ips_max_weight},
    )
