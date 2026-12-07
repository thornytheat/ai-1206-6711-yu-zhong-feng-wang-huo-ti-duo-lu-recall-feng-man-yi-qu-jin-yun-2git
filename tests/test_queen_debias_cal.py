"""Independent unit tests for IPS debiasing, shifted Decimal softmax, ECE, and OOD rejection."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy
from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot, NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import PathScoreDiagnostic, RecalledQueenCandidate
from queen_bee_recall.core import ApiaryOodRejectionError, PolicyInvalidationRegistry
from queen_bee_recall.queen_debias_cal import QueenDebiasCalService


def _policy(ips_floor: float = 0.05, temp: float = 1.35, ood_thresh: float = -0.45) -> ActiveEmbargoPolicy:
    return ActiveEmbargoPolicy(
        version=1,
        config_hash="cal-hash-v1",
        operator_id="vet-lead",
        varroa_quarantine_regions=(),
        varroa_mite_load_threshold_pct=2.0,
        heatwave_embargo_regions=(),
        heatwave_max_ambient_c=36.0,
        max_queen_age_days=45,
        max_transit_hours=72.0,
        ips_propensity_floor=ips_floor,
        temperature_scale=temp,
        energy_ood_threshold=ood_thresh,
        rule_precedence={"varroa_quarantine": 100},
        active_rules=(),
        published_at_utc="2026-05-01T00:00:00Z",
    )


def _cand(lot_id: str, propensity: float, quality: float, accept: float, quantile_score: float) -> RecalledQueenCandidate:
    lot = BreedingQueenLot(
        lot_id=lot_id,
        yard_name=f"Yard {lot_id}",
        yard_region="CN-JL-04",
        subspecies="carniolan",
        mating_line="instrumental_insemination",
        trait_tokens=("carniolan", "vsh", "hygienic", "varroa"),
        climate_vector=(0.5, 0.6, 0.8, 0.7),
        max_safe_temp_c=36.0,
        yard_ambient_c=22.0,
        queen_age_days=16,
        available_cages=12,
        transit_base_hours=24.0,
        varroa_mite_load_pct=0.4,
        historical_propensity=propensity,
        historical_acceptance_rate=accept,
        base_quality_prior=quality,
    )
    diag = PathScoreDiagnostic(3.0, 0.9, 0.8, 1, 1, 1, 0.05, quantile_score)
    return RecalledQueenCandidate(lot=lot, fused_score=0.05, fusion_rank=1, diagnostics=diag)


def _req(tokens: tuple[str, ...] = ("carniolan", "vsh", "hygienic", "varroa")) -> NormalizedBreederRequest:
    return NormalizedBreederRequest(
        request_id="REQ-CAL-1",
        apiary_name="Test Apiary",
        destination_region="CN-JL-04",
        subspecies="carniolan",
        mating_line="instrumental_insemination",
        trait_tokens=tokens,
        raw_query_text=" ".join(tokens),
        target_climate_vector=(0.5, 0.6, 0.8, 0.7),
        forecast_ambient_c=24.0,
        target_queens=6,
        max_transit_hours=48.0,
        request_time_utc="2026-05-12T08:00:00Z",
    )


class TestQueenDebiasCal(unittest.TestCase):
    def setUp(self) -> None:
        self.hub = PolicyInvalidationRegistry("cal-hash-v1")
        self.cfg = {
            "ips_max_weight": 20.0,
            "logit_scale": 4.5,
            "min_domain_token_ratio": 0.25,
            "domain_vocabulary": ["carniolan", "vsh", "hygienic", "varroa", "italian", "nectar"],
        }
        self.svc = QueenDebiasCalService(self.hub, self.cfg)

    def test_extreme_logits_shifted_softmax_and_decimal_unity(self) -> None:
        for logits in ([520.0, 518.5, -550.0], [-550.0, -552.0, -560.0], [1000.0, 999.0, 998.0]):
            f_probs, d_probs = self.svc.softmax_decimal(logits, temperature=1.0)
            self.assertTrue(all(math.isfinite(p) for p in f_probs))
            self.assertAlmostEqual(sum(f_probs), 1.0, places=9)
            self.assertEqual(sum(d_probs), Decimal("1"))
            lse = self.svc.logsumexp(logits)
            self.assertTrue(math.isfinite(lse))

    def test_ips_clipping_and_tail_high_quality_promotion(self) -> None:
        # High-exposure popular yard vs low-exposure high-quality tail yard + ultra-low propensity clipped
        popular = _cand("LOT-POP", propensity=0.90, quality=0.72, accept=0.75, quantile_score=0.80)
        tail_best = _cand("LOT-TAIL", propensity=0.06, quality=0.96, accept=0.97, quantile_score=0.78)
        tiny_clipped = _cand("LOT-CLIP", propensity=0.001, quality=0.60, accept=0.60, quantile_score=0.60)

        pool = self.svc.calibrate_pool(_req(), [popular, tail_best, tiny_clipped], _policy())
        self.assertEqual(pool.status_code, "OK")
        self.assertEqual(pool.candidates[0].lot.lot_id, "LOT-TAIL")
        clipped_item = next(c for c in pool.candidates if c.lot.lot_id == "LOT-CLIP")
        self.assertAlmostEqual(clipped_item.clipped_propensity, 0.05, places=6)
        self.assertAlmostEqual(clipped_item.ips_weight, 20.0, places=6)
        self.assertEqual(Decimal(pool.decimal_probability_sum), Decimal("1"))

    def test_temperature_scaling_reduces_overconfident_ece(self) -> None:
        # Overconfident synthetic validation logits where uncalibrated T=1.0 has high ECE
        overconfident_logits = [
            [4.5, 0.2, 0.1],
            [4.2, 0.5, 0.3],
            [0.4, 3.8, 0.2],
            [3.9, 0.4, 0.1],
            [0.3, 0.2, 4.1],
            [4.0, 0.6, 0.2],
        ]
        # Only half the top-1 predictions are actually right -> T=1.0 is ~0.98 confident vs 0.50 accurate!
        labels = [0, 1, 1, 2, 2, 1]
        report = self.svc.fit_temperature(overconfident_logits, labels, num_bins=5)
        self.assertGreater(report.fitted_temperature, 1.0)
        self.assertLess(report.calibrated_ece, report.uncalibrated_ece)
        self.assertLess(report.calibrated_nll, report.uncalibrated_nll)

    def test_helmholtz_ood_rejection_for_non_apiary_query(self) -> None:
        ood_req = _req(tokens=("semiconductor", "lithography", "photoresist", "turbine"))
        cand = _cand("LOT-A", propensity=0.5, quality=0.9, accept=0.9, quantile_score=0.9)

        pool = self.svc.calibrate_pool(ood_req, [cand], _policy(), strict_ood=False)
        self.assertTrue(pool.ood_rejected)
        self.assertEqual(pool.status_code, "OOD_REJECTED")
        self.assertEqual(pool.ood_reason_code, "QBR_OOD_QUERY_REJECTED")
        self.assertEqual(len(pool.candidates), 0)

        with self.assertRaises(ApiaryOodRejectionError) as ctx:
            self.svc.calibrate_pool(ood_req, [cand], _policy(), strict_ood=True)
        self.assertEqual(ctx.exception.code, "QBR_OOD_QUERY_REJECTED")

    def test_energy_threshold_ood_rejection_on_low_alignment_query(self) -> None:
        # Tokens partially in domain vocabulary, but zero match on candidate lots -> high free energy
        weak_req = _req(tokens=("italian", "royal", "jelly", "propolis"))
        cand = _cand("LOT-CARN", propensity=0.5, quality=0.5, accept=0.5, quantile_score=0.1)
        pool = self.svc.calibrate_pool(weak_req, [cand], _policy(ood_thresh=-2.5), strict_ood=False)
        self.assertTrue(pool.ood_rejected)
        self.assertEqual(pool.ood_reason_code, "QBR_OOD_QUERY_REJECTED")

    def test_empty_candidates_returns_empty_eligible_pool(self) -> None:
        pool = self.svc.calibrate_pool(_req(), [], _policy())
        self.assertEqual(pool.status_code, "EMPTY_ELIGIBLE_POOL")
        self.assertFalse(pool.ood_rejected)


if __name__ == "__main__":
    unittest.main()
