"""Public facade service for IPS debiasing, calibration, and OOD query rejection."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy
from queen_bee_recall.apiary_req_lex.contracts import NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import RecalledQueenCandidate
from queen_bee_recall.core import PolicyInvalidationRegistry
from queen_bee_recall.queen_debias_cal.calibration_ood import (
    compute_expected_calibration_error,
    debias_and_calibrate_pool,
    fit_temperature_scale,
    shifted_logsumexp,
    shifted_softmax_decimal,
)
from queen_bee_recall.queen_debias_cal.contracts import CalibrationEceReport, DebiasedQueenPool


class QueenDebiasCalService:
    """Calibrates and debiases eligible queen candidates with config-hash cache invalidation."""

    MODULE_NAME = "queen_debias_cal"

    def __init__(
        self,
        invalidation_hub: PolicyInvalidationRegistry,
        recall_config: Mapping[str, Any] | None = None,
    ) -> None:
        self._hub = invalidation_hub
        self._recall_config = dict(recall_config or {})
        self._hub.register_module(self.MODULE_NAME)

    def calibrate_pool(
        self,
        request: NormalizedBreederRequest,
        candidates: Sequence[RecalledQueenCandidate],
        policy: ActiveEmbargoPolicy,
        strict_ood: bool = False,
    ) -> DebiasedQueenPool:
        lot_sig = ",".join(c.lot.lot_id for c in candidates)
        cache_key = f"{request.request_id}|{request.raw_query_text}|{int(strict_ood)}|{lot_sig}"
        cached = self._hub.cache_get(self.MODULE_NAME, cache_key)
        if isinstance(cached, DebiasedQueenPool) and cached.config_hash == policy.config_hash:
            return replace(cached, cache_hit=True)

        result = debias_and_calibrate_pool(
            request=request,
            candidates=candidates,
            policy=policy,
            recall_config=self._recall_config,
            strict_ood=strict_ood,
        )
        self._hub.cache_set(self.MODULE_NAME, cache_key, result)
        return result

    def softmax_decimal(self, logits: Sequence[float], temperature: float = 1.0) -> tuple[list[float], list[Decimal]]:
        return shifted_softmax_decimal(logits, temperature=temperature)

    def logsumexp(self, logits: Sequence[float]) -> float:
        return shifted_logsumexp(logits)

    def fit_temperature(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
        num_bins: int = 10,
    ) -> CalibrationEceReport:
        return fit_temperature_scale(logits_batch=logits_batch, labels=labels, num_bins=num_bins)

    def compute_ece(
        self,
        prob_rows: Sequence[Sequence[float]],
        labels: Sequence[int],
        num_bins: int = 10,
    ) -> float:
        return compute_expected_calibration_error(prob_rows=prob_rows, labels=labels, num_bins=num_bins)
