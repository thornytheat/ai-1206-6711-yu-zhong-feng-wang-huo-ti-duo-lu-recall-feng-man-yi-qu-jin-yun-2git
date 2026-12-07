"""Independent unit tests for three-path heterogeneous recall fusion and offline safe evaluation."""

from __future__ import annotations

import unittest

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot, NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit import BreederTriHitService


def _make_request(max_transit_hours: float = 48.0) -> NormalizedBreederRequest:
    return NormalizedBreederRequest(
        request_id="REQ-TRI-1",
        apiary_name="Songhua Apiary",
        destination_region="CN-JL-04",
        subspecies="carniolan",
        mating_line="instrumental_insemination",
        trait_tokens=("carniolan", "vsh", "hygienic", "varroa", "alpine"),
        raw_query_text="carniolan vsh hygienic varroa alpine",
        target_climate_vector=(0.45, 0.65, 0.85, 0.80),
        forecast_ambient_c=23.0,
        target_queens=8,
        max_transit_hours=max_transit_hours,
        request_time_utc="2026-05-12T08:00:00Z",
    )


def _make_lot(
    lot_id: str,
    traits: tuple[str, ...],
    climate: tuple[float, float, float, float],
    transit_hours: float,
    subspecies: str = "carniolan",
    cages: int = 10,
) -> BreedingQueenLot:
    return BreedingQueenLot(
        lot_id=lot_id,
        yard_name=f"Yard {lot_id}",
        yard_region="CN-JL-04",
        subspecies=subspecies,
        mating_line="instrumental_insemination",
        trait_tokens=traits,
        climate_vector=climate,
        max_safe_temp_c=35.0,
        yard_ambient_c=22.0,
        queen_age_days=16,
        available_cages=cages,
        transit_base_hours=transit_hours,
        varroa_mite_load_pct=0.5,
        historical_propensity=0.3,
        historical_acceptance_rate=0.9,
        base_quality_prior=0.88,
    )


class TestBreederTriHit(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BreederTriHitService({"rrf_k": 60, "path_weights": {"trait_bm25": 0.42, "climate_cosine": 0.33, "transit_proximity": 0.25}})
        self.catalog = [
            _make_lot("LOT-A", ("carniolan", "vsh", "hygienic", "varroa", "alpine"), (0.46, 0.64, 0.86, 0.79), 20.0),
            _make_lot("LOT-B", ("carniolan", "docile", "nectar"), (0.40, 0.60, 0.82, 0.70), 16.0),
            _make_lot("LOT-C", ("italian", "royal", "jelly"), (0.85, 0.82, 0.60, 0.20), 42.0, subspecies="italian"),
        ]

    def test_tri_path_recall_ranks_best_trait_climate_match_first(self) -> None:
        report = self.svc.recall(_make_request(), self.catalog)
        self.assertEqual(report.status_code, "OK")
        self.assertEqual(report.candidates[0].lot.lot_id, "LOT-A")
        self.assertEqual([c.fusion_rank for c in report.candidates], [1, 2, 3])

    def test_scale_invariance_under_1000x_bm25_multiplier(self) -> None:
        baseline = self.svc.recall(_make_request(), self.catalog)
        scaled = self.svc.recall(_make_request(), self.catalog, raw_score_multipliers={"trait_bm25": 1000.0})
        self.assertEqual(
            [c.lot.lot_id for c in baseline.candidates],
            [c.lot.lot_id for c in scaled.candidates],
        )
        for c1, c2 in zip(baseline.candidates, scaled.candidates):
            self.assertAlmostEqual(c1.fused_score, c2.fused_score, places=10)

    def test_empty_recall_pool_when_transit_or_stock_impossible(self) -> None:
        tight_req = _make_request(max_transit_hours=5.0)
        report = self.svc.recall(tight_req, self.catalog)
        self.assertEqual(report.status_code, "EMPTY_RECALL_POOL")
        self.assertEqual(len(report.candidates), 0)
        self.assertEqual(report.filtered_out_count, 3)

    def test_zero_stock_lots_excluded_safely(self) -> None:
        zero_stock = [_make_lot("LOT-Z", ("carniolan", "vsh"), (0.45, 0.65, 0.85, 0.80), 10.0, cages=0)]
        report = self.svc.recall(_make_request(), zero_stock)
        self.assertEqual(report.status_code, "EMPTY_RECALL_POOL")

    def test_offline_evaluation_handles_empty_positive_ground_truth_without_div_zero(self) -> None:
        eval_summary = self.svc.evaluate_offline(
            [
                ("Q-EMPTY-1", ["LOT-A", "LOT-B"], []),
                ("Q-EMPTY-2", ["LOT-C"], []),
            ],
            k=3,
        )
        self.assertEqual(eval_summary.evaluated_queries, 0)
        self.assertEqual(eval_summary.empty_positive_queries, 2)
        self.assertEqual(eval_summary.mean_recall_at_k, 0.0)
        self.assertEqual(eval_summary.mean_ndcg_at_k, 0.0)
        self.assertEqual(eval_summary.per_query_status[0]["status_code"], "NO_POSITIVE_GROUND_TRUTH")

    def test_offline_evaluation_mixed_positive_and_empty_queries(self) -> None:
        eval_summary = self.svc.evaluate_offline(
            [
                ("Q-POS", ["LOT-A", "LOT-B", "LOT-C"], ["LOT-A"]),
                ("Q-NOPOS", ["LOT-A"], []),
            ],
            k=3,
        )
        self.assertEqual(eval_summary.evaluated_queries, 1)
        self.assertEqual(eval_summary.empty_positive_queries, 1)
        self.assertAlmostEqual(eval_summary.mean_recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(eval_summary.mean_ndcg_at_k, 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
