"""Independent unit tests for priority-ordered varroa/heatwave embargo arbitration."""

from __future__ import annotations

import itertools
import unittest

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy, EmbargoRuleSpec
from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot, NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import PathScoreDiagnostic, RecalledQueenCandidate
from queen_bee_recall.core import PolicyInvalidationRegistry
from queen_bee_recall.mite_zone_gate import MiteZoneGateService


def _make_policy() -> ActiveEmbargoPolicy:
    rules = (
        EmbargoRuleSpec(
            rule_id="R-VARROA",
            rule_type="varroa_quarantine",
            priority=100,
            regions=("CN-GD-11",),
            threshold_value=2.0,
            effective_start_utc="2026-05-01T00:00:00Z",
            effective_end_utc="2026-06-01T00:00:00Z",
        ),
        EmbargoRuleSpec(
            rule_id="R-HEAT",
            rule_type="heatwave_embargo",
            priority=80,
            regions=("CN-CQ-08",),
            threshold_value=36.0,
            effective_start_utc="2026-05-01T00:00:00Z",
            effective_end_utc="2026-06-01T00:00:00Z",
        ),
        EmbargoRuleSpec(
            rule_id="R-AGE",
            rule_type="queen_age_limit",
            priority=60,
            regions=(),
            threshold_value=45.0,
            effective_start_utc="2026-05-01T00:00:00Z",
            effective_end_utc="2026-06-01T00:00:00Z",
        ),
        EmbargoRuleSpec(
            rule_id="R-TRANSIT",
            rule_type="transit_duration_cap",
            priority=40,
            regions=(),
            threshold_value=72.0,
            effective_start_utc="2026-05-01T00:00:00Z",
            effective_end_utc="2026-06-01T00:00:00Z",
        ),
    )
    return ActiveEmbargoPolicy(
        version=1,
        config_hash="hash-v1",
        operator_id="vet-lead",
        varroa_quarantine_regions=("CN-GD-11",),
        varroa_mite_load_threshold_pct=2.0,
        heatwave_embargo_regions=("CN-CQ-08",),
        heatwave_max_ambient_c=36.0,
        max_queen_age_days=45,
        max_transit_hours=72.0,
        ips_propensity_floor=0.05,
        temperature_scale=1.35,
        energy_ood_threshold=-0.45,
        rule_precedence={
            "varroa_quarantine": 100,
            "heatwave_embargo": 80,
            "queen_age_limit": 60,
            "transit_duration_cap": 40,
            "default_clearance": 0,
        },
        active_rules=rules,
        published_at_utc="2026-05-01T00:00:00Z",
    )


def _cand(lot_id: str, region: str, temp_c: float, mite_pct: float, age: int, transit: float) -> RecalledQueenCandidate:
    lot = BreedingQueenLot(
        lot_id=lot_id,
        yard_name=f"Yard {lot_id}",
        yard_region=region,
        subspecies="carniolan",
        mating_line="instrumental_insemination",
        trait_tokens=("carniolan", "vsh"),
        climate_vector=(0.5, 0.5, 0.8, 0.5),
        max_safe_temp_c=36.0,
        yard_ambient_c=temp_c,
        queen_age_days=age,
        available_cages=10,
        transit_base_hours=transit,
        varroa_mite_load_pct=mite_pct,
        historical_propensity=0.5,
        historical_acceptance_rate=0.9,
        base_quality_prior=0.9,
    )
    diag = PathScoreDiagnostic(1.0, 0.9, 0.8, 1, 1, 1, 0.05, 1.0)
    return RecalledQueenCandidate(lot=lot, fused_score=0.05, fusion_rank=1, diagnostics=diag)


def _req(region: str = "CN-JL-04", temp_c: float = 24.0, ts: str = "2026-05-15T10:00:00Z") -> NormalizedBreederRequest:
    return NormalizedBreederRequest(
        request_id="REQ-GATE-1",
        apiary_name="Test Apiary",
        destination_region=region,
        subspecies="carniolan",
        mating_line="instrumental_insemination",
        trait_tokens=("carniolan", "vsh"),
        raw_query_text="carniolan vsh",
        target_climate_vector=(0.5, 0.5, 0.8, 0.5),
        forecast_ambient_c=temp_c,
        target_queens=5,
        max_transit_hours=60.0,
        request_time_utc=ts,
    )


class TestMiteZoneGate(unittest.TestCase):
    def setUp(self) -> None:
        self.hub = PolicyInvalidationRegistry("hash-v1")
        self.svc = MiteZoneGateService(self.hub)
        self.policy = _make_policy()

    def test_rule_order_invariance_across_permutations(self) -> None:
        # Lot hits ALL 4 rules simultaneously: varroa zone (100), heatwave (80), age 55d (60), transit 80h (40)
        multi_hit = _cand("LOT-MULTI", "CN-GD-11", 39.0, 3.5, 55, 80.0)
        clean_lot = _cand("LOT-CLEAN", "CN-JL-04", 22.0, 0.4, 16, 20.0)
        req = _req()

        baseline = self.svc.evaluate(req, [multi_hit, clean_lot], self.policy)
        self.assertEqual(baseline.intercept_tickets[0].primary_rule_type, "varroa_quarantine")
        self.assertEqual(len(baseline.intercept_tickets[0].matched_rules), 4)

        for perm in list(itertools.permutations(self.policy.active_rules))[:12]:
            report = self.svc.evaluate(req, [multi_hit, clean_lot], self.policy, rules_override=list(perm))
            self.assertEqual(report.intercept_tickets[0].primary_rule_type, "varroa_quarantine")
            self.assertEqual(
                [r.rule_id for r in report.intercept_tickets[0].matched_rules],
                ["R-VARROA", "R-HEAT", "R-AGE", "R-TRANSIT"],
            )
            self.assertEqual([c.lot.lot_id for c in report.eligible_candidates], ["LOT-CLEAN"])

    def test_heatwave_wins_over_queen_age_and_transit(self) -> None:
        heat_and_age = _cand("LOT-HOT-OLD", "CN-CQ-08", 37.5, 0.5, 52, 85.0)
        report = self.svc.evaluate(_req(), [heat_and_age], self.policy)
        self.assertEqual(report.status_code, "ALL_LOTS_EMBARGOED")
        self.assertEqual(report.intercept_tickets[0].primary_rule_type, "heatwave_embargo")
        self.assertEqual(report.intercept_tickets[0].intercept_code, "QBR_BLOCK_HEATWAVE_EMBARGO")

    def test_half_open_utc_window_excludes_exact_end_boundary(self) -> None:
        quarantined = _cand("LOT-Q", "CN-GD-11", 22.0, 0.5, 16, 20.0)
        at_start = self.svc.evaluate(_req(ts="2026-05-01T00:00:00Z"), [quarantined], self.policy)
        at_end = self.svc.evaluate(_req(ts="2026-06-01T00:00:00Z"), [quarantined], self.policy)
        self.assertEqual(at_start.status_code, "ALL_LOTS_EMBARGOED")
        self.assertEqual(at_end.status_code, "OK")

    def test_destination_quarantine_region_blocks_clean_source_lot(self) -> None:
        clean_lot = _cand("LOT-CLEAN", "CN-JL-04", 22.0, 0.4, 16, 20.0)
        report = self.svc.evaluate(_req(region="CN-GD-11"), [clean_lot], self.policy)
        self.assertEqual(report.status_code, "ALL_LOTS_EMBARGOED")
        self.assertEqual(report.intercept_tickets[0].primary_rule_type, "varroa_quarantine")

    def test_empty_candidates_returns_empty_recall_pool(self) -> None:
        report = self.svc.evaluate(_req(), [], self.policy)
        self.assertEqual(report.status_code, "EMPTY_RECALL_POOL")
        self.assertEqual(len(report.eligible_candidates), 0)

    def test_cache_hit_and_invalidation_on_hash_change(self) -> None:
        clean_lot = _cand("LOT-CLEAN", "CN-JL-04", 22.0, 0.4, 16, 20.0)
        first = self.svc.evaluate(_req(), [clean_lot], self.policy)
        second = self.svc.evaluate(_req(), [clean_lot], self.policy)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.hub.publish_hash("hash-v2")
        updated_policy = ActiveEmbargoPolicy(
            **{**self.policy.__dict__, "version": 2, "config_hash": "hash-v2"}
        )
        third = self.svc.evaluate(_req(), [clean_lot], updated_policy)
        self.assertFalse(third.cache_hit)


if __name__ == "__main__":
    unittest.main()
