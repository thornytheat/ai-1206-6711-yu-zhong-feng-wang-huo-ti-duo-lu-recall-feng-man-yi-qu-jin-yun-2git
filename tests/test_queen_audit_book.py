"""Independent unit tests for config-hash-bound audit book persistence and atomic export."""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot
from queen_bee_recall.cage_quota_mix.contracts import CageAllocationItem, CageAllocationPlan
from queen_bee_recall.core import ApiaryPersistenceError, ApiaryWalStore, PolicyInvalidationRegistry
from queen_bee_recall.mite_zone_gate.contracts import EmbargoGateReport, InterceptTicket, MatchedEmbargoRule
from queen_bee_recall.queen_audit_book import QueenAuditBookService
from queen_bee_recall.queen_debias_cal.contracts import CalibratedQueenCandidate, DebiasedQueenPool


def _sample_artifacts(config_hash: str) -> tuple[EmbargoGateReport, DebiasedQueenPool, CageAllocationPlan]:
    lot = BreedingQueenLot(
        lot_id="QB-AUD-1",
        yard_name="Changbai Yard",
        yard_region="CN-JL-04",
        subspecies="carniolan",
        mating_line="instrumental_insemination",
        trait_tokens=("carniolan", "vsh"),
        climate_vector=(0.5, 0.6, 0.8, 0.7),
        max_safe_temp_c=35.0,
        yard_ambient_c=22.0,
        queen_age_days=16,
        available_cages=12,
        transit_base_hours=24.0,
        varroa_mite_load_pct=0.4,
        historical_propensity=0.3,
        historical_acceptance_rate=0.95,
        base_quality_prior=0.92,
    )
    ticket = InterceptTicket(
        ticket_id="TKT-AUD-1",
        request_id="REQ-AUD-1",
        lot_id="QB-BLOCK-9",
        yard_region="CN-GD-11",
        destination_region="CN-JL-04",
        primary_rule_type="varroa_quarantine",
        primary_rule_id="RULE-VARROA-ZONE-01",
        primary_priority=100,
        intercept_code="QBR_BLOCK_VARROA_QUARANTINE",
        matched_rules=(
            MatchedEmbargoRule("RULE-VARROA-ZONE-01", "varroa_quarantine", 100, "QBR_BLOCK_VARROA_QUARANTINE", "zone"),
        ),
        policy_version=1,
        config_hash=config_hash,
    )
    gate = EmbargoGateReport(
        request_id="REQ-AUD-1",
        status_code="OK",
        policy_version=1,
        config_hash=config_hash,
        eligible_candidates=(),
        intercept_tickets=(ticket,),
    )
    cal = CalibratedQueenCandidate(lot, 0.05, 0.3, 3.33, 2.0, 1.5, 1.0, Decimal("1"), 1)
    pool = DebiasedQueenPool(
        request_id="REQ-AUD-1",
        status_code="OK",
        config_hash=config_hash,
        ood_rejected=False,
        ood_reason_code="",
        free_energy=-1.8,
        domain_token_ratio=1.0,
        temperature_scale=1.35,
        ips_propensity_floor=0.05,
        decimal_probability_sum="1",
        candidates=(cal,),
    )
    alloc = CageAllocationPlan(
        request_id="REQ-AUD-1",
        status_code="OK",
        target_queens=5,
        effective_target_queens=5,
        allocated_total_cages=5,
        total_available_cages=12,
        conservation_verified=True,
        allocations=(CageAllocationItem("QB-AUD-1", "Changbai Yard", "CN-JL-04", 5, 12, "1", "0.000000", False),),
    )
    return gate, pool, alloc


class TestQueenAuditBook(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.hub = PolicyInvalidationRegistry("aud-hash-v1")
        self.wal = ApiaryWalStore(self.tmp_dir / "audit_wal.sqlite3")
        self.svc = QueenAuditBookService(self.wal, self.hub)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_and_query_persists_tickets_and_allocations(self) -> None:
        gate, pool, alloc = _sample_artifacts("aud-hash-v1")
        rec = self.svc.record(
            request_id="REQ-AUD-1",
            apiary_name="Songhua Coop",
            destination_region="CN-JL-04",
            policy_version=1,
            config_hash="aud-hash-v1",
            status_code="OK",
            target_queens=5,
            gate_report=gate,
            calibrated_pool=pool,
            allocation_plan=alloc,
        )
        self.assertEqual(rec.allocated_total_cages, 5)
        self.assertEqual(rec.intercepted_count, 1)

        res = self.svc.query(request_id="REQ-AUD-1")
        self.assertEqual(res.matched_records, 1)
        self.assertEqual(res.records[0].config_hash, "aud-hash-v1")
        self.assertEqual(res.records[0].intercept_tickets[0]["intercept_code"], "QBR_BLOCK_VARROA_QUARANTINE")

    def test_query_cache_hit_and_invalidation_on_new_record_or_hash(self) -> None:
        gate, pool, alloc = _sample_artifacts("aud-hash-v1")
        self.svc.record("REQ-AUD-1", "A", "CN-JL-04", 1, "aud-hash-v1", "OK", 5, gate, pool, alloc)

        q1 = self.svc.query()
        q2 = self.svc.query()
        self.assertFalse(q1.cache_hit)
        self.assertTrue(q2.cache_hit)

        self.hub.publish_hash("aud-hash-v2")
        q3 = self.svc.query()
        self.assertFalse(q3.cache_hit)
        self.assertEqual(q3.active_config_hash, "aud-hash-v2")

    def test_filter_by_config_hash(self) -> None:
        gate1, pool1, alloc1 = _sample_artifacts("hash-one")
        gate2, pool2, alloc2 = _sample_artifacts("hash-two")
        self.svc.record("REQ-1", "A", "CN-JL-04", 1, "hash-one", "OK", 5, gate1, pool1, alloc1)
        self.svc.record("REQ-2", "B", "CN-JL-04", 2, "hash-two", "OK", 5, gate2, pool2, alloc2)

        only_two = self.svc.query(config_hash="hash-two")
        self.assertEqual(only_two.total_records, 2)
        self.assertEqual(only_two.matched_records, 1)
        self.assertEqual(only_two.records[0].request_id, "REQ-2")

    def test_atomic_json_export_roundtrip(self) -> None:
        gate, pool, alloc = _sample_artifacts("aud-hash-v1")
        self.svc.record("REQ-EXP", "Export Coop", "CN-JL-04", 1, "aud-hash-v1", "OK", 5, gate, pool, alloc)
        out_file = self.tmp_dir / "exports" / "audit_snapshot.json"
        written = self.svc.export_json(out_file)
        self.assertTrue(written.exists())
        data = json.loads(written.read_text("utf-8"))
        self.assertEqual(data["total_records"], 1)
        self.assertEqual(data["records"][0]["request_id"], "REQ-EXP")

    def test_atomic_export_to_blocker_file_parent_raises_readonly_error(self) -> None:
        blocker = self.tmp_dir / "file_not_dir"
        blocker.write_text("occupied", encoding="utf-8")
        with self.assertRaises(ApiaryPersistenceError) as ctx:
            self.svc.export_json(blocker / "snapshot.json")
        self.assertEqual(ctx.exception.code, "QBR_PERSISTENCE_READONLY")

    def test_empty_audit_book_returns_zero_records(self) -> None:
        empty = self.svc.query()
        self.assertEqual(empty.total_records, 0)
        self.assertEqual(empty.matched_records, 0)


if __name__ == "__main__":
    unittest.main()
