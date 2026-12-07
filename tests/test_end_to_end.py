"""End-to-end tests covering CLI, HTTP server, sample data, and cross-module version propagation."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from queen_bee_recall.cli import QueenRecallRuntime, main as cli_main
from queen_bee_recall.server import create_server


def _http_request(url: str, method: str = "GET", payload: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndQueenRecall(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.sqlite3"
        self.project_root = Path(__file__).resolve().parents[1]
        self.config_dir = self.project_root / "configs"
        self.sample_dir = self.project_root / "sample_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_and_degraded_subcommands(self) -> None:
        export_path = self.tmp_dir / "demo_export.json"
        rc_demo = cli_main(
            [
                "demo",
                "--db-path",
                str(self.db_path),
                "--config-dir",
                str(self.config_dir),
                "--sample-dir",
                str(self.sample_dir),
                "--export-json",
                str(export_path),
            ]
        )
        self.assertEqual(rc_demo, 0)
        self.assertTrue(export_path.exists())
        exported = json.loads(export_path.read_text("utf-8"))
        self.assertEqual(exported["total_records"], 2)

        rc_deg = cli_main(
            [
                "degraded",
                "--db-path",
                str(self.db_path),
                "--config-dir",
                str(self.config_dir),
                "--sample-dir",
                str(self.sample_dir),
            ]
        )
        self.assertEqual(rc_deg, 0)
        runtime = QueenRecallRuntime(db_path=self.db_path, config_dir=self.config_dir, sample_dir=self.sample_dir)
        audit = runtime.query_audit(limit=20)
        statuses = {r["request_id"]: r["status_code"] for r in audit["records"]}
        self.assertEqual(statuses["REQ-DEG-HEAT-VARROA"], "ALL_LOTS_EMBARGOED")
        self.assertEqual(statuses["REQ-DEG-OOD-NONAPIARY"], "OOD_REJECTED")
        self.assertEqual(statuses["REQ-DEG-EMPTY-MATCH"], "EMPTY_RECALL_POOL")

    def test_config_hash_invalidation_across_modules_on_publish_and_rollback(self) -> None:
        runtime = QueenRecallRuntime(db_path=self.db_path, config_dir=self.config_dir, sample_dir=self.sample_dir)
        nominal_req = json.loads((self.sample_dir / "apiary_requests_nominal.json").read_text("utf-8"))[0]

        # Warm caches in mite_zone_gate, queen_debias_cal, and queen_audit_book at v1
        res_v1_first = runtime.execute_recall(nominal_req)
        res_v1_second = runtime.execute_recall(nominal_req)
        self.assertEqual(res_v1_first["status_code"], "OK")
        self.assertTrue(res_v1_second["embargo_gate"]["cache_hit"])
        self.assertTrue(res_v1_second["calibrated_pool"]["cache_hit"])
        runtime.query_audit()
        audit_warm = runtime.query_audit()
        self.assertTrue(audit_warm["cache_hit"])
        hash_v1 = res_v1_first["config_hash"]

        # Publish v2 expanding varroa quarantine to CN-JL-04 (destination & Changbai Yard) + changing ips_floor
        pub_res = runtime.publish_ban(
            {
                "expected_version": 1,
                "varroa_quarantine_regions": ["CN-GD-11", "CN-HN-14", "CN-JL-04"],
                "ips_propensity_floor": 0.15,
                "reason": "jl_varroa_quarantine",
            }
        )
        hash_v2 = pub_res["config_hash"]
        self.assertNotEqual(hash_v1, hash_v2)
        self.assertEqual(
            pub_res["invalidation_report"]["cleared_modules"],
            ["mite_zone_gate", "queen_audit_book", "queen_debias_cal"],
        )

        # Immediately execute same request: caches invalidated, v2 quarantines CN-JL-04
        res_v2 = runtime.execute_recall(nominal_req)
        self.assertEqual(res_v2["config_hash"], hash_v2)
        self.assertFalse(res_v2["embargo_gate"]["cache_hit"])
        self.assertFalse(res_v2["calibrated_pool"]["cache_hit"])
        self.assertEqual(res_v2["status_code"], "ALL_LOTS_EMBARGOED")
        audit_after_pub = runtime.query_audit()
        self.assertFalse(audit_after_pub["cache_hit"])

        # Rollback to v1: caches invalidate again and nominal recall succeeds again
        rb_res = runtime.rollback_ban({"target_version": 1, "expected_version": 2, "reason": "lift_jl_ban"})
        self.assertEqual(rb_res["config_hash"], hash_v1)
        res_restored = runtime.execute_recall(nominal_req)
        self.assertFalse(res_restored["embargo_gate"]["cache_hit"])
        self.assertEqual(res_restored["status_code"], "OK")
        self.assertEqual(res_restored["cage_allocation"]["allocated_total_cages"], 10)

    def test_http_server_full_lifecycle_and_routes(self) -> None:
        srv = create_server(
            host="127.0.0.1",
            port=0,
            db_path=str(self.db_path),
            config_dir=str(self.config_dir),
            sample_dir=str(self.sample_dir),
        )
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            s_health, health = _http_request(f"{base}/healthz")
            self.assertEqual(s_health, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["active_version"], 1)

            s_routes, routes = _http_request(f"{base}/routes")
            self.assertEqual(s_routes, 200)
            paths = {r["path"] for r in routes["routes"]}
            self.assertEqual(
                paths,
                {
                    "/healthz",
                    "/routes",
                    "/api/queen/recall",
                    "/api/queen/ban/publish",
                    "/api/queen/ban/rollback",
                    "/api/queen/audit",
                },
            )

            nominal_req = json.loads((self.sample_dir / "apiary_requests_nominal.json").read_text("utf-8"))[0]
            s_rec, rec_body = _http_request(f"{base}/api/queen/recall", method="POST", payload=nominal_req)
            self.assertEqual(s_rec, 200)
            self.assertEqual(rec_body["cage_allocation"]["allocated_total_cages"], 10)

            s_pub, pub_body = _http_request(
                f"{base}/api/queen/ban/publish",
                method="POST",
                payload={"expected_version": 1, "heatwave_max_ambient_c": 33.5, "reason": "http_heat"},
            )
            self.assertEqual(s_pub, 200)
            self.assertEqual(pub_body["active_version"], 2)

            s_rb, rb_body = _http_request(
                f"{base}/api/queen/ban/rollback",
                method="POST",
                payload={"target_version": 1, "expected_version": 2, "reason": "http_rb"},
            )
            self.assertEqual(s_rb, 200)
            self.assertEqual(rb_body["active_version"], 1)

            s_aud, aud_body = _http_request(f"{base}/api/queen/audit?request_id=REQ-NOM-2026-01")
            self.assertEqual(s_aud, 200)
            self.assertEqual(aud_body["matched_records"], 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_server_rejects_malformed_and_stale_requests(self) -> None:
        srv = create_server(
            host="127.0.0.1",
            port=0,
            db_path=str(self.db_path),
            config_dir=str(self.config_dir),
            sample_dir=str(self.sample_dir),
        )
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            s_bad, err_bad = _http_request(f"{base}/api/queen/recall", method="POST", payload={"request_id": "BAD"})
            self.assertEqual(s_bad, 400)
            self.assertEqual(err_bad["error"]["code"], "QBR_MISSING_REQUEST_FIELDS")

            s_stale, err_stale = _http_request(
                f"{base}/api/queen/ban/publish",
                method="POST",
                payload={"expected_version": 99, "heatwave_max_ambient_c": 32.0},
            )
            self.assertEqual(s_stale, 409)
            self.assertEqual(err_stale["error"]["code"], "QBR_STALE_POLICY_VERSION")

            s_404, err_404 = _http_request(f"{base}/api/queen/unknown")
            self.assertEqual(s_404, 404)
            self.assertEqual(err_404["error"]["code"], "QBR_ROUTE_NOT_FOUND")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cli_publish_and_rollback_roundtrip(self) -> None:
        pub_payload = json.dumps({"expected_version": 1, "heatwave_max_ambient_c": 34.0, "reason": "cli_pub"})
        rc_pub = cli_main(
            [
                "publish",
                "--db-path",
                str(self.db_path),
                "--config-dir",
                str(self.config_dir),
                "--sample-dir",
                str(self.sample_dir),
                "--payload-json",
                pub_payload,
            ]
        )
        self.assertEqual(rc_pub, 0)

        rc_rb = cli_main(
            [
                "rollback",
                "--db-path",
                str(self.db_path),
                "--config-dir",
                str(self.config_dir),
                "--sample-dir",
                str(self.sample_dir),
                "--target-version",
                "1",
                "--expected-version",
                "2",
                "--reason",
                "cli_rb",
            ]
        )
        self.assertEqual(rc_rb, 0)

    def test_cli_invalid_payload_returns_nonzero_exit_code(self) -> None:
        rc = cli_main(
            [
                "recall",
                "--db-path",
                str(self.db_path),
                "--config-dir",
                str(self.config_dir),
                "--sample-dir",
                str(self.sample_dir),
                "--request-json",
                '{"request_id": "ONLY-ID"}',
            ]
        )
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
