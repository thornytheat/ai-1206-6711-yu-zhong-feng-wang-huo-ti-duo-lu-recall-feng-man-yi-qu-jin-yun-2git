"""Tests for the cold-start apiary trial adjudication subsystem.

Covers the task invariants:
* evidence-based TRIAL_APPROVED vs REJECTED decisions with quota + validity window;
* embargo-zone yards can never enter the release pool (even with perfect evidence);
* one order -> one result document; retries replay without new documents/cage occupancy;
* rule publish/rollback never voids stored conclusions; re-issue keeps a traceable chain;
* deterministic max-fill allocation invariant to yard input order;
* CLI and HTTP entry points.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from queen_bee_recall.cli import QueenRecallRuntime, main as cli_main
from queen_bee_recall.cold_start_trial import (
    ColdStartTrialService,
    ColdTrialIdempotencyConflictError,
    ColdTrialOrderNotFoundError,
    adjudicate_cold_start_order,
    is_cold_start_payload,
    load_trial_policy,
    parse_cold_start_order_payload,
)
from queen_bee_recall.cold_start_trial.evidence import compute_evidence_hash
from queen_bee_recall.apiary_req_lex import ApiaryReqLexService
from queen_bee_recall.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "configs"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
SAMPLE_ORDER_ID = "SUP-CS-20260718-001"


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------

def pedigree_bundle(
    generations: int = 3,
    *,
    broken: bool = False,
    status: str = "verified",
    cert_id: str = "PED-TEST-001",
    issued: str = "2026-07-02T00:00:00Z",
    omit_hash: bool = False,
    bad_hash: bool = False,
) -> dict[str, Any]:
    links: list[dict[str, Any]] = []
    previous_queen: str | None = None
    for gen in range(1, generations + 1):
        queen_id = f"Q-T{gen:02d}"
        link: dict[str, Any] = {"generation": gen, "queen_id": queen_id, "record_ref": f"REC-TEST-{gen}"}
        if gen == 1:
            link["sire_ref"] = "DRONE-YARD-TEST"
        else:
            dam = "Q-BROKEN-LINK" if broken and gen == generations else previous_queen
            link["dam_id"] = dam
            link["sire_ref"] = "DRONE-YARD-TEST"
        links.append(link)
        previous_queen = queen_id
    bundle: dict[str, Any] = {
        "certificate_id": cert_id,
        "issuer": "Test National Bee Breeding Registry",
        "issued_at_utc": issued,
        "verification_status": status,
        "lineage_chain": links,
    }
    if not omit_hash:
        digest = compute_evidence_hash(bundle, "certificate_hash")
        if bad_hash:
            digest = ("1" if digest[0] == "0" else "0") + digest[1:]
        bundle["certificate_hash"] = digest
    return bundle


def mite_bundle(
    *,
    tested: str = "2026-07-10T10:00:00Z",
    load: float = 0.4,
    vsh: float | None = 0.85,
    hygienic: float | None = 90.0,
    status: str = "verified",
    omit_hash: bool = False,
    bad_hash: bool = False,
    certified: bool = False,
    report_id: str = "MR-TEST-001",
) -> dict[str, Any]:
    bundle: dict[str, Any] = {
        "report_id": report_id,
        "lab": "Test Apicultural Inspection Laboratory",
        "method": "combined_mite_wash_vsh_hygienic",
        "sampled_at_utc": "2026-07-09T08:00:00Z",
        "tested_at_utc": tested,
        "verification_status": status,
        "varroa_mite_load_pct": load,
    }
    if vsh is not None:
        bundle["vsh_score"] = vsh
    if hygienic is not None:
        bundle["hygienic_removal_pct"] = hygienic
    if certified:
        bundle["resistance_certified"] = True
        bundle["resistance_certificate_id"] = "RC-TEST-001"
    if not omit_hash:
        digest = compute_evidence_hash(bundle, "report_hash")
        if bad_hash:
            digest = ("1" if digest[0] == "0" else "0") + digest[1:]
        bundle["report_hash"] = "sha256:" + digest
    return bundle


def make_yard(
    lot_id: str = "CS-T-01",
    region: str = "CN-JL-06",
    *,
    pedigree: dict[str, Any] | None = None,
    mite: dict[str, Any] | None = None,
    cages: int = 12,
    ambient: float = 22.0,
    max_safe_temp: float = 36.0,
    transit_hours: float = 24.0,
    mite_load: float = 0.5,
    history_count: int = 0,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "lot_id": lot_id,
        "yard_id": f"Y-{lot_id}",
        "yard_name": f"Test Cold-Start Yard {lot_id}",
        "yard_region": region,
        "subspecies": "carniolan",
        "mating_line": "instrumental_insemination",
        "trait_tokens": ["carniolan", "vsh", "hygienic", "varroa"],
        "climate_vector": [0.45, 0.62, 0.85, 0.80],
        "max_safe_temp_c": max_safe_temp,
        "yard_ambient_c": ambient,
        "queen_age_days": 15,
        "available_cages": cages,
        "transit_base_hours": transit_hours,
        "varroa_mite_load_pct": mite_load,
        "historical_propensity": 0.5,
        "historical_acceptance_rate": 0.0,
        "base_quality_prior": 0.5,
        "mailing_history_count": history_count,
    }
    if pedigree is not None:
        record["pedigree_evidence"] = pedigree
    if mite is not None:
        record["mite_recheck_evidence"] = mite
    return record


def make_order(
    order_id: str = "SUP-TEST-1",
    yards: list[dict[str, Any]] | None = None,
    *,
    target: int = 10,
    destination: str = "CN-JL-04",
    when: str = "2026-07-18T14:00:00Z",
    forecast: float = 34.0,
) -> dict[str, Any]:
    return {
        "order_id": order_id,
        "order_type": "cold_start_replenishment",
        "request_id": f"REQ-{order_id}",
        "apiary_name": "Test Breeding Cooperative",
        "destination_region": destination,
        "subspecies": "carniolan",
        "mating_line": "instrumental_insemination",
        "trait_query": "carniolan vsh hygienic varroa",
        "target_climate_vector": [0.45, 0.62, 0.85, 0.80],
        "forecast_ambient_c": forecast,
        "target_queens": target,
        "max_transit_hours": 48.0,
        "request_time_utc": when,
        "operator": "test-intake",
        "cold_start_yards": make_good_yards() if yards is None else yards,
    }


def make_good_yards() -> list[dict[str, Any]]:
    return [
        make_yard(
            "CS-GOOD-A",
            "CN-JL-06",
            pedigree=pedigree_bundle(4, cert_id="PED-GOOD-A"),
            mite=mite_bundle(report_id="MR-GOOD-A", load=0.32, vsh=0.91, hygienic=95.0),
            cages=16,
        ),
        make_yard(
            "CS-GOOD-B",
            "CN-HE-05",
            pedigree=pedigree_bundle(3, cert_id="PED-GOOD-B"),
            mite=mite_bundle(report_id="MR-GOOD-B", load=0.40, vsh=0.86, hygienic=92.0),
            cages=14,
        ),
        make_yard(
            "CS-GOOD-C",
            "CN-ZJ-09",
            pedigree=pedigree_bundle(2, cert_id="PED-GOOD-C"),
            mite=mite_bundle(report_id="MR-GOOD-C", load=0.62, vsh=None, hygienic=86.0),
            cages=12,
        ),
    ]


def _http_request(url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class ColdTrialRuntimeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "cold_trial.sqlite3"
        self.runtime = QueenRecallRuntime(
            db_path=self.db_path,
            config_dir=CONFIG_DIR,
            sample_dir=SAMPLE_DIR,
        )
        batch = json.loads((SAMPLE_DIR / "cold_start_replenishment.json").read_text("utf-8"))
        self.sample_order = batch["orders"][0]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def submit_sample(self) -> dict[str, Any]:
        return self.runtime.execute_cold_start_trial(self.sample_order)


# ---------------------------------------------------------------------------
# shipped sample batch: full decision matrix
# ---------------------------------------------------------------------------

class TestColdStartSampleBatch(ColdTrialRuntimeTestCase):
    def test_sample_batch_matches_specified_decision_matrix(self) -> None:
        view = self.submit_sample()
        doc = view["document"]

        self.assertEqual(view["order_id"], SAMPLE_ORDER_ID)
        self.assertEqual(view["document_id"], f"CTD-{SAMPLE_ORDER_ID}-R1")
        self.assertEqual(view["revision"], 1)
        self.assertFalse(view["idempotent_replay"])
        self.assertTrue(view["shippable"])
        self.assertEqual(view["status_code"], "TRIAL_ORDER_ISSUED")
        self.assertEqual(doc["document_type"], "COLD_START_TRIAL_SHIPMENT_ORDER")

        totals = doc["totals"]
        self.assertEqual(totals["candidate_yard_count"], 11)
        self.assertEqual(totals["approved_count"], 3)
        self.assertEqual(totals["rejected_count"], 5)
        self.assertEqual(totals["embargo_excluded_count"], 3)
        self.assertEqual(totals["target_queens"], 30)
        self.assertEqual(totals["approved_quota_cap_total"], 30)
        self.assertEqual(totals["allocated_total_cages"], 30)
        self.assertEqual(totals["reserved_total_cages"], 30)
        self.assertTrue(totals["fully_filled"])
        self.assertAlmostEqual(totals["fulfillment_ratio"], 1.0, places=6)

        decisions = {d["lot_id"]: d for d in doc["decisions"]}
        approved = {lid: d for lid, d in decisions.items() if d["decision"] == "TRIAL_APPROVED"}
        self.assertEqual(set(approved), {"CS-JL-01", "CS-HE-02", "CS-ZJ-03"})
        self.assertEqual(
            {lid: d["decision_grade"] for lid, d in approved.items()},
            {"CS-JL-01": "A", "CS-HE-02": "A", "CS-ZJ-03": "B"},
        )
        self.assertEqual(
            {lid: d["trial_quota_cap"] for lid, d in approved.items()},
            {"CS-JL-01": 12, "CS-HE-02": 12, "CS-ZJ-03": 6},
        )
        self.assertEqual(
            {lid: d["allocated_cages"] for lid, d in approved.items()},
            {"CS-JL-01": 12, "CS-HE-02": 12, "CS-ZJ-03": 6},
        )
        # Grade A window = 21 days, grade B = 10 days from order request anchor.
        self.assertEqual(approved["CS-JL-01"]["trial_valid_from_utc"], "2026-07-18T14:00:00Z")
        self.assertEqual(approved["CS-JL-01"]["trial_valid_until_utc"], "2026-08-08T14:00:00Z")
        self.assertEqual(approved["CS-HE-02"]["trial_valid_until_utc"], "2026-08-08T14:00:00Z")
        self.assertEqual(approved["CS-ZJ-03"]["trial_valid_until_utc"], "2026-07-28T14:00:00Z")

        # Downstream labeling: trial-only evidence basis, never historical.
        notice = doc["acceptance_notice"]
        self.assertTrue(notice["must_not_treat_as_established_history"])
        self.assertEqual(notice["acceptance_basis"], "VERIFIABLE_PEDIGREE_CERTIFICATE_AND_VARROA_RECHECK_EVIDENCE")
        for line in doc["release_lines"]:
            self.assertEqual(line["supplier_class"], "COLD_START_TRIAL")
            self.assertEqual(line["mailing_history_count"], 0)
            self.assertIn("TRIAL_ONLY", line["labels"])
            self.assertTrue(line["shipment_eligible"])
            self.assertIsNotNone(line["trial_valid_until_utc"])

        # Rejection reason coverage for every evidence defect class in the sample.
        rejected = {lid: d for lid, d in decisions.items() if d["decision"] == "REJECTED"}
        self.assertIn("QBR_CS_PEDIGREE_CHAIN_BROKEN", rejected["CS-XJ-04"]["reason_codes"])
        self.assertIn("QBR_CS_MITE_RECHECK_HASH_MISMATCH", rejected["CS-SC-05"]["reason_codes"])
        self.assertIn("QBR_CS_MITE_RECHECK_MISSING", rejected["CS-YN-06"]["reason_codes"])
        self.assertIn("QBR_CS_MITE_RECHECK_STALE", rejected["CS-FJ-10"]["reason_codes"])
        self.assertIn("QBR_CS_MITE_LOAD_EXCEEDS_TRIAL_CAP", rejected["CS-SD-11"]["reason_codes"])
        self.assertIn("QBR_CS_RESISTANCE_EVIDENCE_INSUFFICIENT", rejected["CS-SD-11"]["reason_codes"])

        # Embargo-zone yards are hard-excluded, including the perfect-evidence GD yard.
        embargoed = {e["lot_id"]: e for e in doc["embargo_excluded"]}
        self.assertEqual(set(embargoed), {"CS-GD-07", "CS-CQ-08", "CS-HN-09"})
        self.assertEqual(embargoed["CS-GD-07"]["embargo_ticket"]["intercept_code"], "QBR_BLOCK_VARROA_QUARANTINE")
        self.assertEqual(embargoed["CS-CQ-08"]["embargo_ticket"]["intercept_code"], "QBR_BLOCK_HEATWAVE_EMBARGO")
        self.assertEqual(embargoed["CS-HN-09"]["embargo_ticket"]["intercept_code"], "QBR_BLOCK_VARROA_QUARANTINE")
        for lot_id in ("CS-GD-07", "CS-CQ-08", "CS-HN-09"):
            self.assertEqual(decisions[lot_id]["allocated_cages"], 0)
            self.assertIsNone(decisions[lot_id]["reservation_id"])

        reserved_lots = {r["lot_id"] for r in doc["cage_reservations"]}
        self.assertEqual(reserved_lots, set(approved))
        self.assertEqual(view["reservation_count"], 3)
        self.assertEqual(view["reservation_total_cages"], 30)
        keys = [r["reservation_key"] for r in doc["cage_reservations"]]
        self.assertEqual(len(keys), len(set(keys)))

        # Rule binding snapshots are attached to the immutable sheet.
        active_policy = self.runtime.ban_store.get_active_policy()
        self.assertEqual(doc["policy_binding"]["embargo_policy_version"], active_policy.version)
        self.assertEqual(doc["policy_binding"]["embargo_config_hash"], active_policy.config_hash)
        self.assertEqual(
            doc["policy_binding"]["trial_rule_hash"],
            self.runtime.cold_trial.trial_rule_hash,
        )
        self.assertEqual(doc["policy_binding"]["trial_policy_version"], 1)


# ---------------------------------------------------------------------------
# idempotency, rule versioning and reissue traceability
# ---------------------------------------------------------------------------

class TestIdempotencyVersioningAndReissue(ColdTrialRuntimeTestCase):
    def test_retries_replay_same_document_and_reservations(self) -> None:
        first = self.submit_sample()
        first_doc_id = first["document_id"]
        first_content = first["content_hash"]

        for _ in range(3):
            replay = self.submit_sample()
            self.assertTrue(replay["idempotent_replay"])
            self.assertEqual(replay["document_id"], first_doc_id)
            self.assertEqual(replay["revision"], 1)
            self.assertEqual(replay["content_hash"], first_content)
            self.assertEqual(replay["reservation_total_cages"], 30)

        history = self.runtime.cold_trial.get_revision_history(SAMPLE_ORDER_ID)
        self.assertEqual(len(history["documents"]), 1)
        self.assertEqual(len(history["cage_reservations"]), 3)
        self.assertEqual(sum(r["reserved_cages"] for r in history["cage_reservations"]), 30)

        # A brand-new service instance over the same SQLite file (process restart)
        # still replays the stored order instead of issuing a second sheet.
        restarted = ColdStartTrialService(
            wal_store=self.runtime.wal_store,
            ban_store=self.runtime.ban_store,
            trial_policy=self.runtime.cold_trial_policy,
        )
        after_restart = restarted.submit_order(self.sample_order)
        self.assertTrue(after_restart["idempotent_replay"])
        self.assertEqual(after_restart["document_id"], first_doc_id)

    def test_rule_publish_and_rollback_do_not_void_stored_conclusion(self) -> None:
        first = self.submit_sample()
        hash_v1 = first["document"]["policy_binding"]["embargo_config_hash"]
        content_v1 = first["content_hash"]

        # Publish v2 that additionally quarantines the order destination CN-JL-04.
        pub = self.runtime.publish_ban(
            {
                "expected_version": 1,
                "varroa_quarantine_regions": ["CN-GD-11", "CN-HN-14", "CN-JL-04"],
                "reason": "jl_varroa_emergency",
            }
        )
        hash_v2 = pub["config_hash"]
        self.assertEqual(pub["active_version"], 2)
        self.assertNotEqual(hash_v1, hash_v2)
        self.assertEqual(self.runtime.ban_store.get_active_policy().config_hash, hash_v2)

        # A retry under v2 must return the original R1 conclusion bound to v1.
        retry_under_v2 = self.submit_sample()
        self.assertTrue(retry_under_v2["idempotent_replay"])
        self.assertEqual(retry_under_v2["document_id"], f"CTD-{SAMPLE_ORDER_ID}-R1")
        self.assertEqual(retry_under_v2["content_hash"], content_v1)
        self.assertEqual(
            retry_under_v2["document"]["policy_binding"]["embargo_config_hash"],
            hash_v1,
        )
        self.assertEqual(
            retry_under_v2["document"]["policy_binding"]["embargo_policy_version"],
            1,
        )
        self.assertEqual(retry_under_v2["reservation_total_cages"], 30)

        # Rollback to v1; the stored sheet remains the same immutable R1.
        rb = self.runtime.rollback_ban(
            {"target_version": 1, "expected_version": 2, "reason": "lift_jl_ban"}
        )
        self.assertEqual(rb["config_hash"], hash_v1)
        retry_after_rb = self.submit_sample()
        self.assertEqual(retry_after_rb["document_id"], f"CTD-{SAMPLE_ORDER_ID}-R1")
        self.assertEqual(retry_after_rb["content_hash"], content_v1)

    def test_reissue_appends_revision_chain_and_keeps_old_sheet_traceable(self) -> None:
        first = self.submit_sample()
        original_content = first["content_hash"]
        original_alloc = {
            d["lot_id"]: d["allocated_cages"] for d in first["document"]["decisions"]
        }

        reissued = self.runtime.reissue_cold_trial(
            SAMPLE_ORDER_ID, reason="downstream_reprint", operator="audit-clerk"
        )
        self.assertFalse(reissued["idempotent_replay"])
        self.assertTrue(reissued["reissue"])
        self.assertEqual(reissued["revision"], 2)
        self.assertEqual(reissued["document_id"], f"CTD-{SAMPLE_ORDER_ID}-R2")
        self.assertEqual(reissued["reissued_from_document_id"], f"CTD-{SAMPLE_ORDER_ID}-R1")
        self.assertEqual(reissued["content_hash"], original_content)
        self.assertEqual(
            {d["lot_id"]: d["allocated_cages"] for d in reissued["document"]["decisions"]},
            original_alloc,
        )

        history = self.runtime.cold_trial.get_revision_history(SAMPLE_ORDER_ID)
        chain = history["revision_chain"]
        self.assertEqual([c["revision"] for c in chain], [1, 2])
        self.assertEqual(chain[0]["issue_kind"], "INITIAL")
        self.assertIsNone(chain[0]["reissue_of_document_id"])
        self.assertEqual(chain[1]["issue_kind"], "REISSUE")
        self.assertEqual(chain[1]["reissue_of_document_id"], f"CTD-{SAMPLE_ORDER_ID}-R1")

        # Old R1 sheet is still fully readable and unchanged.
        r1 = next(doc for doc in history["documents"] if doc["revision"] == 1)
        self.assertEqual(r1["content_hash"], original_content)
        self.assertEqual(
            {d["lot_id"]: d["allocated_cages"] for d in r1["document"]["decisions"]},
            original_alloc,
        )
        self.assertEqual(r1["document"]["document_id"], f"CTD-{SAMPLE_ORDER_ID}-R1")

        # Re-issuing does not create duplicate cage occupancy.
        reservations = self.runtime.cold_trial.ledger.list_reservations(SAMPLE_ORDER_ID)
        self.assertEqual(len(reservations), 3)
        self.assertEqual(sum(r["reserved_cages"] for r in reservations), 30)
        self.assertEqual(len({r["reservation_key"] for r in reservations}), 3)

        # A third reissue extends the chain.
        third = self.runtime.reissue_cold_trial(SAMPLE_ORDER_ID, reason="second_reprint")
        self.assertEqual(third["revision"], 3)
        history2 = self.runtime.cold_trial.get_revision_history(SAMPLE_ORDER_ID)
        self.assertEqual([c["revision"] for c in history2["revision_chain"]], [1, 2, 3])
        self.assertEqual(
            len(self.runtime.cold_trial.ledger.list_reservations(SAMPLE_ORDER_ID)), 3
        )

    def test_same_order_id_different_payload_is_conflict(self) -> None:
        self.submit_sample()
        conflicting = json.loads(json.dumps(self.sample_order))
        conflicting["target_queens"] = 29
        with self.assertRaises(ColdTrialIdempotencyConflictError) as ctx:
            self.runtime.execute_cold_start_trial(conflicting)
        self.assertEqual(ctx.exception.code, "QBR_COLD_TRIAL_IDEMPOTENCY_CONFLICT")
        self.assertEqual(ctx.exception.http_status, 409)

    def test_unknown_order_queries_and_reissues_are_404(self) -> None:
        with self.assertRaises(ColdTrialOrderNotFoundError) as ctx:
            self.runtime.query_cold_trial_order("ORDER-DOES-NOT-EXIST")
        self.assertEqual(ctx.exception.http_status, 404)
        with self.assertRaises(ColdTrialOrderNotFoundError):
            self.runtime.reissue_cold_trial("ORDER-DOES-NOT-EXIST")


# ---------------------------------------------------------------------------
# evidence gate matrix on synthetic orders
# ---------------------------------------------------------------------------

class TestEvidenceAndEmbargoGates(ColdTrialRuntimeTestCase):
    def _submit_one_yard(self, yard: dict[str, Any], order_id: str, **order_kw: Any) -> dict[str, Any]:
        payload = make_order(order_id=order_id, yards=[yard], target=order_kw.pop("target", 10), **order_kw)
        return self.runtime.execute_cold_start_trial(payload)

    def test_missing_pedigree_rejected(self) -> None:
        yard = make_yard("CS-EV-1", pedigree=None, mite=mite_bundle(report_id="MR-EV-1"))
        view = self._submit_one_yard(yard, "SUP-EV-MISS-PED")
        doc = view["document"]
        self.assertEqual(doc["status_code"], "COLD_TRIAL_NO_SHIPMENT")
        self.assertFalse(doc["shippable"])
        decision = doc["decisions"][0]
        self.assertEqual(decision["decision"], "REJECTED")
        self.assertIn("QBR_CS_PEDIGREE_EVIDENCE_MISSING", decision["reason_codes"])
        self.assertEqual(doc["cage_reservations"], [])

    def test_tampered_pedigree_hash_rejected(self) -> None:
        yard = make_yard(
            "CS-EV-2",
            pedigree=pedigree_bundle(cert_id="PED-EV-2", bad_hash=True),
            mite=mite_bundle(report_id="MR-EV-2"),
        )
        view = self._submit_one_yard(yard, "SUP-EV-BAD-PED-HASH")
        codes = view["document"]["decisions"][0]["reason_codes"]
        self.assertIn("QBR_CS_PEDIGREE_HASH_MISMATCH", codes)

    def test_broken_lineage_chain_rejected(self) -> None:
        yard = make_yard(
            "CS-EV-3",
            pedigree=pedigree_bundle(2, broken=True, cert_id="PED-EV-3"),
            mite=mite_bundle(report_id="MR-EV-3"),
        )
        view = self._submit_one_yard(yard, "SUP-EV-BROKEN-CHAIN")
        codes = view["document"]["decisions"][0]["reason_codes"]
        self.assertIn("QBR_CS_PEDIGREE_CHAIN_BROKEN", codes)

    def test_incomplete_lineage_rejected(self) -> None:
        yard = make_yard(
            "CS-EV-4",
            pedigree=pedigree_bundle(1, cert_id="PED-EV-4"),
            mite=mite_bundle(report_id="MR-EV-4"),
        )
        view = self._submit_one_yard(yard, "SUP-EV-SHORT-CHAIN")
        codes = view["document"]["decisions"][0]["reason_codes"]
        self.assertIn("QBR_CS_PEDIGREE_CHAIN_INCOMPLETE", codes)

    def test_stale_mite_recheck_rejected(self) -> None:
        yard = make_yard(
            "CS-EV-5",
            pedigree=pedigree_bundle(cert_id="PED-EV-5"),
            mite=mite_bundle(report_id="MR-EV-5", tested="2026-01-10T10:00:00Z"),
        )
        view = self._submit_one_yard(yard, "SUP-EV-STALE-MITE")
        codes = view["document"]["decisions"][0]["reason_codes"]
        self.assertIn("QBR_CS_MITE_RECHECK_STALE", codes)

    def test_tampered_mite_report_hash_rejected(self) -> None:
        yard = make_yard(
            "CS-EV-6",
            pedigree=pedigree_bundle(cert_id="PED-EV-6"),
            mite=mite_bundle(report_id="MR-EV-6", bad_hash=True),
        )
        view = self._submit_one_yard(yard, "SUP-EV-BAD-MITE-HASH")
        codes = view["document"]["decisions"][0]["reason_codes"]
        self.assertIn("QBR_CS_MITE_RECHECK_HASH_MISMATCH", codes)

    def test_high_mite_load_without_resistance_marker_rejected(self) -> None:
        yard = make_yard(
            "CS-EV-7",
            mite_load=1.8,
            pedigree=pedigree_bundle(cert_id="PED-EV-7"),
            mite=mite_bundle(report_id="MR-EV-7", load=1.8, vsh=None, hygienic=None),
        )
        view = self._submit_one_yard(yard, "SUP-EV-HIGH-MITE")
        codes = view["document"]["decisions"][0]["reason_codes"]
        self.assertIn("QBR_CS_MITE_LOAD_EXCEEDS_TRIAL_CAP", codes)
        self.assertIn("QBR_CS_RESISTANCE_EVIDENCE_INSUFFICIENT", codes)

    def test_verified_status_but_unverified_bundle_rejected(self) -> None:
        yard = make_yard(
            "CS-EV-8",
            pedigree=pedigree_bundle(cert_id="PED-EV-8", status="pending"),
            mite=mite_bundle(report_id="MR-EV-8"),
        )
        view = self._submit_one_yard(yard, "SUP-EV-PENDING")
        codes = view["document"]["decisions"][0]["reason_codes"]
        self.assertIn("QBR_CS_PEDIGREE_CERTIFICATE_INVALID", codes)

    def test_embargo_zone_yard_excluded_even_with_perfect_evidence(self) -> None:
        yard = make_yard(
            "CS-EV-GD",
            region="CN-GD-11",
            cages=20,
            ambient=37.2,
            max_safe_temp=38.0,
            mite_load=3.4,
            pedigree=pedigree_bundle(4, cert_id="PED-EV-GD"),
            mite=mite_bundle(report_id="MR-EV-GD", load=0.35, vsh=0.95, hygienic=96.0),
        )
        view = self._submit_one_yard(yard, "SUP-EV-GD-ZONE")
        doc = view["document"]
        self.assertEqual(doc["status_code"], "COLD_TRIAL_NO_SHIPMENT")
        decision = doc["decisions"][0]
        self.assertEqual(decision["decision"], "EMBARGO_EXCLUDED")
        self.assertIn("QBR_CS_EMBARGO_ZONE", decision["reason_codes"])
        self.assertEqual(decision["embargo_ticket"]["primary_rule_type"], "varroa_quarantine")
        self.assertEqual(doc["release_lines"], [])
        self.assertEqual(doc["cage_reservations"], [])

    def test_embargo_destination_blocks_evidence_complete_yard(self) -> None:
        yard = make_yard(
            "CS-EV-JL",
            region="CN-JL-06",
            pedigree=pedigree_bundle(4, cert_id="PED-EV-DEST"),
            mite=mite_bundle(report_id="MR-EV-DEST"),
        )
        view = self._submit_one_yard(yard, "SUP-EV-DEST-HN", destination="CN-HN-14")
        decision = view["document"]["decisions"][0]
        self.assertEqual(decision["decision"], "EMBARGO_EXCLUDED")
        self.assertEqual(decision["embargo_ticket"]["yard_region"], "CN-JL-06")
        self.assertEqual(decision["embargo_ticket"]["destination_region"], "CN-HN-14")

    def test_minimal_grade_b_gets_small_quota_and_short_window(self) -> None:
        yard = make_yard(
            "CS-EV-B",
            cages=12,
            pedigree=pedigree_bundle(2, cert_id="PED-EV-B"),
            mite=mite_bundle(report_id="MR-EV-B", load=0.8, vsh=None, hygienic=82.0),
        )
        view = self._submit_one_yard(yard, "SUP-EV-GRADE-B", target=20)
        doc = view["document"]
        self.assertEqual(doc["status_code"], "TRIAL_ORDER_ISSUED")
        decision = doc["decisions"][0]
        self.assertEqual(decision["decision"], "TRIAL_APPROVED")
        self.assertEqual(decision["decision_grade"], "B")
        self.assertEqual(decision["trial_quota_cap"], 6)
        self.assertEqual(decision["allocated_cages"], 6)
        self.assertEqual(decision["trial_valid_until_utc"], "2026-07-28T14:00:00Z")
        self.assertEqual(view["reservation_total_cages"], 6)

    def test_empty_yard_pool_still_emits_one_document(self) -> None:
        payload = make_order(order_id="SUP-EV-EMPTY", yards=[], target=5)
        view = self.runtime.execute_cold_start_trial(payload)
        self.assertEqual(view["status_code"], "COLD_TRIAL_EMPTY_POOL")
        self.assertFalse(view["shippable"])
        replay = self.runtime.execute_cold_start_trial(payload)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["document_id"], view["document_id"])


# ---------------------------------------------------------------------------
# quota maximization and ordering invariance
# ---------------------------------------------------------------------------

class TestTrialQuotaAllocation(ColdTrialRuntimeTestCase):
    def test_max_fill_caps_sum_when_demand_exceeds_capacity(self) -> None:
        payload = make_order(order_id="SUP-QUOTA-MAX", yards=make_good_yards(), target=100)
        view = self.runtime.execute_cold_start_trial(payload)
        totals = view["document"]["totals"]
        self.assertEqual(totals["target_queens"], 100)
        self.assertEqual(totals["allocated_total_cages"], 30)
        self.assertFalse(totals["fully_filled"])
        self.assertAlmostEqual(totals["fulfillment_ratio"], 0.3, places=6)
        alloc = {d["lot_id"]: d["allocated_cages"] for d in view["document"]["decisions"]}
        self.assertEqual(alloc, {"CS-GOOD-A": 12, "CS-GOOD-B": 12, "CS-GOOD-C": 6})

    def test_scarce_demand_served_by_strongest_evidence_first(self) -> None:
        payload = make_order(order_id="SUP-QUOTA-SCARCE", yards=make_good_yards(), target=5)
        view = self.runtime.execute_cold_start_trial(payload)
        alloc = {d["lot_id"]: d["allocated_cages"] for d in view["document"]["decisions"]}
        self.assertEqual(sum(alloc.values()), 5)
        # CS-GOOD-A has the deepest pedigree and strongest assay score.
        self.assertEqual(alloc["CS-GOOD-A"], 5)
        self.assertEqual(alloc["CS-GOOD-B"], 0)
        self.assertEqual(alloc["CS-GOOD-C"], 0)

    def test_order_level_policy_cap_binds(self) -> None:
        limited_service = ColdStartTrialService(
            wal_store=self.runtime.wal_store,
            ban_store=self.runtime.ban_store,
            trial_policy={**self.runtime.cold_trial_policy, "max_trial_cages_per_order": 10},
        )
        payload = make_order(order_id="SUP-QUOTA-ORDERCAP", yards=make_good_yards(), target=30)
        view = limited_service.submit_order(payload)
        self.assertEqual(view["document"]["totals"]["allocated_total_cages"], 10)
        self.assertEqual(view["document"]["policy_binding"]["trial_policy_snapshot"]["max_trial_cages_per_order"], 10)

    def test_decision_content_invariant_to_yard_input_permutation(self) -> None:
        yards = make_good_yards()
        policy = load_trial_policy(CONFIG_DIR / "cold_start_trial_policy.json")
        active = self.runtime.ban_store.get_active_policy()

        payload_a = make_order(order_id="SUP-PERM", yards=yards, target=20)
        input_a = parse_cold_start_order_payload(payload_a, ApiaryReqLexService())
        doc_a = adjudicate_cold_start_order(
            input_a, policy, active, issued_at_utc="2026-07-18T15:00:00Z"
        )

        payload_b = make_order(order_id="SUP-PERM", yards=list(reversed(yards)), target=20)
        input_b = parse_cold_start_order_payload(payload_b, ApiaryReqLexService())
        doc_b = adjudicate_cold_start_order(
            input_b, policy, active, issued_at_utc="2026-07-18T15:00:00Z"
        )
        self.assertEqual(doc_a.content_hash, doc_b.content_hash)
        alloc_a = [(d.lot_id, d.allocated_cages) for d in doc_a.decisions]
        alloc_b = [(d.lot_id, d.allocated_cages) for d in doc_b.decisions]
        self.assertEqual(alloc_a, alloc_b)

    def test_is_cold_start_payload_detection(self) -> None:
        self.assertTrue(is_cold_start_payload({"cold_start_yards": []}))
        self.assertTrue(is_cold_start_payload({"order_type": "cold_start_replenishment"}))
        self.assertFalse(is_cold_start_payload({"request_id": "REQ-NORMAL"}))
        self.assertFalse(is_cold_start_payload("not-a-mapping"))


# ---------------------------------------------------------------------------
# HTTP and CLI entry points
# ---------------------------------------------------------------------------

class TestColdTrialHttpAndCli(ColdTrialRuntimeTestCase):
    def test_http_lifecycle_idempotency_reissue_and_recall_entry(self) -> None:
        srv = create_server(
            host="127.0.0.1",
            port=0,
            db_path=str(self.db_path),
            config_dir=str(CONFIG_DIR),
            sample_dir=str(SAMPLE_DIR),
        )
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"

            status, body = _http_request(f"{base}/api/queen/cold-trial/orders", method="POST", payload=self.sample_order)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["document_type"], "COLD_START_TRIAL_SHIPMENT_ORDER")
            oid = body["order_id"]
            self.assertEqual(body["status_code"], "TRIAL_ORDER_ISSUED")
            self.assertEqual(body["totals"]["allocated_total_cages"], 30)

            status, retry = _http_request(f"{base}/api/queen/cold-trial/orders", method="POST", payload=self.sample_order)
            self.assertEqual(status, 200)
            self.assertTrue(retry["idempotent_replay"])
            self.assertEqual(retry["document_id"], body["document_id"])

            status, got = _http_request(f"{base}/api/queen/cold-trial/orders/{oid}")
            self.assertEqual(status, 200)
            self.assertEqual(got["document"]["revision"], 1)
            self.assertEqual(len(got["revision_chain"]), 1)

            # The shared recall entry routes replenishment payloads into the flow.
            status, recalled = _http_request(f"{base}/api/queen/recall", method="POST", payload=self.sample_order)
            self.assertEqual(status, 200, recalled)
            self.assertEqual(recalled["document_type"], "COLD_START_TRIAL_SHIPMENT_ORDER")
            self.assertTrue(recalled["idempotent_replay"])
            self.assertEqual(recalled["document_id"], body["document_id"])

            # Path alias compatibility.
            status, alias = _http_request(f"{base}/api/queen/cold-start/orders", method="POST", payload=self.sample_order)
            self.assertEqual(status, 200, alias)
            self.assertTrue(alias["idempotent_replay"])
            self.assertEqual(alias["document_id"], body["document_id"])

            status, reissued = _http_request(
                f"{base}/api/queen/cold-trial/orders/{oid}/reissue",
                method="POST",
                payload={"reason": "http_reprint", "operator": "http-clerk"},
            )
            self.assertEqual(status, 200, reissued)
            self.assertEqual(reissued["revision"], 2)
            self.assertEqual(reissued["reissued_from_document_id"], f"CTD-{oid}-R1")

            # After reissue the current sheet is R2 and the chain is traceable.
            status, got_after = _http_request(f"{base}/api/queen/cold-trial/orders/{oid}")
            self.assertEqual(status, 200)
            self.assertEqual(got_after["document"]["revision"], 2)
            self.assertEqual([c["revision"] for c in got_after["revision_chain"]], [1, 2])

            status, listing = _http_request(f"{base}/api/queen/cold-trial/orders?limit=10")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(listing["total_orders"], 1)
            self.assertTrue(any(o["order_id"] == oid for o in listing["orders"]))

            status, missing = _http_request(f"{base}/api/queen/cold-trial/orders/NO-SUCH-ORDER")
            self.assertEqual(status, 404)
            self.assertEqual(missing["error"]["code"], "QBR_COLD_TRIAL_ORDER_NOT_FOUND")

            status, reissue_missing = _http_request(
                f"{base}/api/queen/cold-trial/orders/NO-SUCH-ORDER/reissue",
                method="POST",
                payload={},
            )
            self.assertEqual(status, 404)
            self.assertEqual(reissue_missing["error"]["code"], "QBR_COLD_TRIAL_ORDER_NOT_FOUND")
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def test_cli_batch_reissue_ledger_and_single_file(self) -> None:
        export_path = self.tmp_dir / "cold_ledger_export.json"
        rc_batch = cli_main(
            [
                "cold-trial",
                "--db-path", str(self.db_path),
                "--config-dir", str(CONFIG_DIR),
                "--sample-dir", str(SAMPLE_DIR),
                "--export-json", str(export_path),
            ]
        )
        self.assertEqual(rc_batch, 0)
        self.assertTrue(export_path.exists())
        snapshot = json.loads(export_path.read_text("utf-8"))
        self.assertGreaterEqual(snapshot["total_orders"], 1)
        self.assertGreaterEqual(snapshot["total_documents"], 1)
        self.assertGreaterEqual(snapshot["total_reservations"], 3)

        rc_reissue = cli_main(
            [
                "cold-reissue",
                "--order-id", SAMPLE_ORDER_ID,
                "--db-path", str(self.db_path),
                "--config-dir", str(CONFIG_DIR),
                "--sample-dir", str(SAMPLE_DIR),
                "--reason", "cli_reprint",
            ]
        )
        self.assertEqual(rc_reissue, 0)

        rc_ledger = cli_main(
            [
                "cold-ledger",
                "--order-id", SAMPLE_ORDER_ID,
                "--db-path", str(self.db_path),
                "--config-dir", str(CONFIG_DIR),
                "--sample-dir", str(SAMPLE_DIR),
            ]
        )
        self.assertEqual(rc_ledger, 0)

        single_path = self.tmp_dir / "single_order.json"
        single_order = make_order(
            order_id="SUP-CLI-SINGLE-1",
            yards=[make_yard("CS-CLI-1", pedigree=pedigree_bundle(3, cert_id="PED-CLI-1"),
                              mite=mite_bundle(report_id="MR-CLI-1"))],
            target=8,
        )
        single_path.write_text(json.dumps(single_order, ensure_ascii=False), encoding="utf-8")
        rc_single = cli_main(
            [
                "cold-trial",
                "--order-file", str(single_path),
                "--db-path", str(self.db_path),
                "--config-dir", str(CONFIG_DIR),
                "--sample-dir", str(SAMPLE_DIR),
            ]
        )
        self.assertEqual(rc_single, 0)
        view = self.runtime.query_cold_trial_order("SUP-CLI-SINGLE-1")
        self.assertEqual(view["status_code"], "TRIAL_ORDER_ISSUED")
        self.assertEqual(view["document"]["totals"]["allocated_total_cages"], 8)


if __name__ == "__main__":
    unittest.main()
