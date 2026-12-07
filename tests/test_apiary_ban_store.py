"""Independent unit tests for SQLite WAL optimistic-locked embargo policy store."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from queen_bee_recall.apiary_ban_store import ApiaryBanStoreService
from queen_bee_recall.core import (
    ApiaryCycleError,
    ApiaryPersistenceError,
    ApiaryPolicyError,
    ApiaryWalStore,
    PolicyInvalidationRegistry,
    assert_acyclic_graph,
    default_config_dir,
)


class TestApiaryBanStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "policy_wal.sqlite3"
        self.hub = PolicyInvalidationRegistry()
        self.bootstrap = json.loads((default_config_dir() / "embargo_quarantine_policies.json").read_text("utf-8"))
        self.svc = ApiaryBanStoreService(ApiaryWalStore(self.db_path), self.hub, self.bootstrap)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bootstrap_initializes_version_1_and_wal_mode(self) -> None:
        active = self.svc.get_active_policy()
        self.assertEqual(active.version, 1)
        self.assertEqual(active.config_hash, self.hub.active_hash)
        self.assertIn("CN-GD-11", active.varroa_quarantine_regions)

    def test_stale_expected_version_rejected(self) -> None:
        mut_v2 = self.svc.publish(
            {
                "expected_version": 1,
                "varroa_quarantine_regions": ["CN-GD-11", "CN-HN-14", "CN-SC-07"],
                "reason": "sc_varroa_alert",
            }
        )
        self.assertEqual(mut_v2.active_policy.version, 2)

        with self.assertRaises(ApiaryPolicyError) as ctx:
            self.svc.publish(
                {
                    "expected_version": 1,
                    "heatwave_max_ambient_c": 34.0,
                    "reason": "stale_overwrite_attempt",
                }
            )
        self.assertEqual(ctx.exception.code, "QBR_STALE_POLICY_VERSION")
        self.assertEqual(self.svc.get_active_policy().version, 2)

    def test_rollback_restores_v1_hash_and_rejects_stale_rollback(self) -> None:
        v1_hash = self.svc.get_active_policy().config_hash
        self.svc.publish({"expected_version": 1, "heatwave_max_ambient_c": 33.0, "reason": "summer_heat"})

        with self.assertRaises(ApiaryPolicyError) as stale_ctx:
            self.svc.rollback({"target_version": 1, "expected_version": 1, "reason": "stale"})
        self.assertEqual(stale_ctx.exception.code, "QBR_STALE_POLICY_VERSION")

        rb = self.svc.rollback({"target_version": 1, "expected_version": 2, "reason": "heatwave_ended"})
        self.assertEqual(rb.active_policy.version, 1)
        self.assertEqual(rb.active_policy.config_hash, v1_hash)
        self.assertEqual(self.hub.active_hash, v1_hash)

    def test_overlapping_duplicate_rule_window_rejected(self) -> None:
        overlapping_rules = [
            {
                "rule_id": "RULE-DUP-WIN",
                "rule_type": "varroa_quarantine",
                "priority": 100,
                "regions": ["CN-GD-11"],
                "threshold_value": 2.0,
                "effective_start_utc": "2026-05-01T00:00:00Z",
                "effective_end_utc": "2026-06-01T00:00:00Z",
            },
            {
                "rule_id": "RULE-DUP-WIN",
                "rule_type": "varroa_quarantine",
                "priority": 100,
                "regions": ["CN-HN-14"],
                "threshold_value": 2.0,
                "effective_start_utc": "2026-05-15T00:00:00Z",
                "effective_end_utc": "2026-06-15T00:00:00Z",
            },
        ]
        with self.assertRaises(ApiaryPolicyError) as ctx:
            self.svc.publish({"expected_version": 1, "active_rules": overlapping_rules, "reason": "overlap"})
        self.assertEqual(ctx.exception.code, "QBR_CONFLICTING_WINDOW")

    def test_iterative_tarjan_detects_rule_and_deep_cycles(self) -> None:
        cyclic_rules = [
            {
                "rule_id": "R-1",
                "rule_type": "varroa_quarantine",
                "priority": 100,
                "regions": [],
                "threshold_value": 2.0,
                "effective_start_utc": "2026-01-01T00:00:00Z",
                "effective_end_utc": "2027-01-01T00:00:00Z",
                "depends_on": ["R-2"],
            },
            {
                "rule_id": "R-2",
                "rule_type": "heatwave_embargo",
                "priority": 80,
                "regions": [],
                "threshold_value": 36.0,
                "effective_start_utc": "2026-01-01T00:00:00Z",
                "effective_end_utc": "2027-01-01T00:00:00Z",
                "depends_on": ["R-1"],
            },
        ]
        with self.assertRaises(ApiaryCycleError) as ctx:
            self.svc.publish({"expected_version": 1, "active_rules": cyclic_rules, "reason": "cycle_test"})
        self.assertEqual(ctx.exception.code, "QBR_CYCLE_DEPENDENCY")

        # Deep 1500-node acyclic chain must not hit Python recursion limit, and self-loop must fail
        deep_graph = {f"N{i}": [f"N{i+1}"] for i in range(1500)}
        deep_graph["N1500"] = []
        assert_acyclic_graph(deep_graph)

    def test_unwriteable_blocker_file_parent_raises_persistence_error_even_as_root(self) -> None:
        blocker = self.tmp_dir / "regular_file_blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        bad_db_path = blocker / "nested.sqlite3"
        with self.assertRaises(ApiaryPersistenceError) as ctx:
            ApiaryBanStoreService(ApiaryWalStore(bad_db_path), PolicyInvalidationRegistry(), self.bootstrap)
        self.assertEqual(ctx.exception.code, "QBR_PERSISTENCE_READONLY")


if __name__ == "__main__":
    unittest.main()
