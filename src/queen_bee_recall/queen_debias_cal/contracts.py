"""Data contracts for IPS-debiased, temperature-calibrated queen pools and ECE reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot


@dataclass(frozen=True)
class CalibratedQueenCandidate:
    """Single eligible queen lot with IPS weight, calibrated logit, and Decimal probability."""

    lot: BreedingQueenLot
    fused_score: float
    clipped_propensity: float
    ips_weight: float
    debiased_logit: float
    calibrated_logit: float
    probability_float: float
    probability_decimal: Decimal
    final_rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot.lot_id,
            "yard_name": self.lot.yard_name,
            "yard_region": self.lot.yard_region,
            "available_cages": self.lot.available_cages,
            "fused_score": round(self.fused_score, 8),
            "clipped_propensity": round(self.clipped_propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "debiased_logit": round(self.debiased_logit, 6),
            "calibrated_logit": round(self.calibrated_logit, 6),
            "probability_float": round(self.probability_float, 10),
            "probability_decimal": str(self.probability_decimal),
            "final_rank": self.final_rank,
        }


@dataclass(frozen=True)
class DebiasedQueenPool:
    """Calibrated queen candidate pool with OOD Helmholtz free-energy diagnostics."""

    request_id: str
    status_code: str
    config_hash: str
    ood_rejected: bool
    ood_reason_code: str
    free_energy: float
    domain_token_ratio: float
    temperature_scale: float
    ips_propensity_floor: float
    decimal_probability_sum: str
    candidates: tuple[CalibratedQueenCandidate, ...]
    cache_hit: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status_code": self.status_code,
            "config_hash": self.config_hash,
            "ood_rejected": self.ood_rejected,
            "ood_reason_code": self.ood_reason_code,
            "free_energy": round(self.free_energy, 6),
            "domain_token_ratio": round(self.domain_token_ratio, 6),
            "temperature_scale": round(self.temperature_scale, 4),
            "ips_propensity_floor": round(self.ips_propensity_floor, 6),
            "decimal_probability_sum": self.decimal_probability_sum,
            "calibrated_count": len(self.candidates),
            "candidates": [c.to_dict() for c in self.candidates],
            "cache_hit": self.cache_hit,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CalibrationEceReport:
    """Expected Calibration Error comparison before and after temperature scaling."""

    uncalibrated_ece: float
    calibrated_ece: float
    fitted_temperature: float
    uncalibrated_nll: float
    calibrated_nll: float
    num_samples: int
    num_bins: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "uncalibrated_ece": round(self.uncalibrated_ece, 8),
            "calibrated_ece": round(self.calibrated_ece, 8),
            "fitted_temperature": round(self.fitted_temperature, 4),
            "uncalibrated_nll": round(self.uncalibrated_nll, 8),
            "calibrated_nll": round(self.calibrated_nll, 8),
            "num_samples": self.num_samples,
            "num_bins": self.num_bins,
        }
