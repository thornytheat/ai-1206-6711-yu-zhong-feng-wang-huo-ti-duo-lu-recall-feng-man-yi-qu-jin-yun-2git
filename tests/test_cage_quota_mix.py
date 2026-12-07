"""Independent unit tests for Hamilton largest-remainder integer queen cage allocation."""

from __future__ import annotations

import unittest
from decimal import Decimal

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot
from queen_bee_recall.cage_quota_mix import CageQuotaMixService
from queen_bee_recall.core import ApiaryValidationError
from queen_bee_recall.queen_debias_cal.contracts import CalibratedQueenCandidate


def _cal_cand(lot_id: str, region: str, prob_str: str, available_cages: int, rank: int) -> CalibratedQueenCandidate:
    lot = BreedingQueenLot(
        lot_id=lot_id,
        yard_name=f"Yard {lot_id}",
        yard_region=region,
        subspecies="carniolan",
        mating_line="instrumental_insemination",
        trait_tokens=("carniolan", "vsh"),
        climate_vector=(0.5, 0.5, 0.8, 0.5),
        max_safe_temp_c=36.0,
        yard_ambient_c=22.0,
        queen_age_days=16,
        available_cages=available_cages,
        transit_base_hours=24.0,
        varroa_mite_load_pct=0.4,
        historical_propensity=0.5,
        historical_acceptance_rate=0.9,
        base_quality_prior=0.9,
    )
    dec_p = Decimal(prob_str)
    return CalibratedQueenCandidate(
        lot=lot,
        fused_score=0.05,
        clipped_propensity=0.5,
        ips_weight=2.0,
        debiased_logit=1.0,
        calibrated_logit=0.8,
        probability_float=float(dec_p),
        probability_decimal=dec_p,
        final_rank=rank,
    )


class TestCageQuotaMix(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CageQuotaMixService()

    def test_equal_shares_hamilton_conservation_vs_naive_round(self) -> None:
        # Naive rounding of 10 * (1/3) = 3.333 -> 3+3+3 = 9 != 10
        cands = [
            _cal_cand("LOT-1", "CN-JL-04", "0.33333333333333333334", 10, 1),
            _cal_cand("LOT-2", "CN-JL-04", "0.33333333333333333333", 10, 2),
            _cal_cand("LOT-3", "CN-JL-04", "0.33333333333333333333", 10, 3),
        ]
        plan = self.svc.allocate("REQ-HAM-1", cands, target_queens=10)
        self.assertEqual(plan.status_code, "OK")
        self.assertEqual(plan.allocated_total_cages, 10)
        self.assertTrue(self.svc.verify_conservation(plan))
        self.assertEqual([a.allocated_cages for a in plan.allocations], [4, 3, 3])

    def test_stock_cap_redistribution_conserves_target_queens(self) -> None:
        # Top yard has 70% weight but only 3 cages available; surplus must spill to others
        cands = [
            _cal_cand("LOT-CAP", "CN-JL-04", "0.70", 3, 1),
            _cal_cand("LOT-B", "CN-SC-07", "0.20", 10, 2),
            _cal_cand("LOT-C", "CN-HE-05", "0.10", 10, 3),
        ]
        plan = self.svc.allocate("REQ-CAP-1", cands, target_queens=10)
        self.assertEqual(plan.allocated_total_cages, 10)
        self.assertTrue(self.svc.verify_conservation(plan))
        by_id = {a.lot_id: a for a in plan.allocations}
        self.assertEqual(by_id["LOT-CAP"].allocated_cages, 3)
        self.assertTrue(by_id["LOT-CAP"].capped_by_stock)
        self.assertEqual(by_id["LOT-B"].allocated_cages + by_id["LOT-C"].allocated_cages, 7)

    def test_partial_stock_conservation_when_demand_exceeds_total_supply(self) -> None:
        cands = [
            _cal_cand("LOT-1", "CN-JL-04", "0.60", 2, 1),
            _cal_cand("LOT-2", "CN-SC-07", "0.40", 3, 2),
        ]
        plan = self.svc.allocate("REQ-PARTIAL", cands, target_queens=20)
        self.assertEqual(plan.status_code, "PARTIAL_STOCK_ALLOCATED")
        self.assertEqual(plan.effective_target_queens, 5)
        self.assertEqual(plan.allocated_total_cages, 5)
        self.assertTrue(self.svc.verify_conservation(plan))

    def test_empty_candidates_and_zero_stock_handled_cleanly(self) -> None:
        empty_plan = self.svc.allocate("REQ-EMPTY", [], target_queens=5)
        self.assertEqual(empty_plan.status_code, "EMPTY_ALLOCATION_POOL")
        self.assertEqual(empty_plan.allocated_total_cages, 0)

        zero_cands = [_cal_cand("LOT-Z", "CN-JL-04", "1.0", 0, 1)]
        zero_plan = self.svc.allocate("REQ-ZERO", zero_cands, target_queens=5)
        self.assertEqual(zero_plan.status_code, "ZERO_CAGE_STOCK")
        self.assertEqual(zero_plan.allocated_total_cages, 0)

    def test_region_summary_aggregation(self) -> None:
        cands = [
            _cal_cand("LOT-1", "CN-JL-04", "0.50", 10, 1),
            _cal_cand("LOT-2", "CN-JL-04", "0.25", 10, 2),
            _cal_cand("LOT-3", "CN-SC-07", "0.25", 10, 3),
        ]
        plan = self.svc.allocate("REQ-SUM", cands, target_queens=8)
        summary = self.svc.summarize_by_region(plan)
        self.assertEqual(summary, {"CN-JL-04": 6, "CN-SC-07": 2})

    def test_invalid_non_positive_target_rejected(self) -> None:
        cands = [_cal_cand("LOT-1", "CN-JL-04", "1.0", 10, 1)]
        with self.assertRaises(ApiaryValidationError) as ctx:
            self.svc.allocate("REQ-BAD", cands, target_queens=0)
        self.assertEqual(ctx.exception.code, "QBR_INVALID_TARGET_QUEENS")


if __name__ == "__main__":
    unittest.main()
