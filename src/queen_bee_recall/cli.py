"""Runtime pipeline orchestrator and CLI entry point for queen_bee_recall."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_ban_store import ApiaryBanStoreService
from queen_bee_recall.apiary_req_lex import ApiaryReqLexService
from queen_bee_recall.breeder_tri_hit import BreederTriHitService
from queen_bee_recall.cage_quota_mix import CageQuotaMixService
from queen_bee_recall.cold_start_trial import (
    ColdStartTrialService,
    is_cold_start_payload,
    load_trial_policy,
)
from queen_bee_recall.core import (
    ApiaryValidationError,
    ApiaryWalStore,
    PolicyInvalidationRegistry,
    QueenRecallError,
    assert_acyclic_graph,
    default_config_dir,
    default_db_path,
    load_json_file,
)
from queen_bee_recall.mite_zone_gate import MiteZoneGateService
from queen_bee_recall.queen_audit_book import QueenAuditBookService
from queen_bee_recall.queen_debias_cal import QueenDebiasCalService

MODULE_DEPENDENCY_GRAPH: dict[str, tuple[str, ...]] = {
    "apiary_req_lex": (),
    "apiary_ban_store": (),
    "breeder_tri_hit": ("apiary_req_lex",),
    "mite_zone_gate": ("apiary_req_lex", "breeder_tri_hit", "apiary_ban_store"),
    "queen_debias_cal": ("apiary_req_lex", "breeder_tri_hit", "mite_zone_gate", "apiary_ban_store"),
    "cage_quota_mix": ("queen_debias_cal",),
    "queen_audit_book": ("apiary_ban_store", "mite_zone_gate", "queen_debias_cal", "cage_quota_mix"),
    "cold_start_trial": ("apiary_req_lex", "mite_zone_gate", "apiary_ban_store"),
}


def default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


class QueenRecallRuntime:
    """Wires all seven independent domain services into a cohesive recall & embargo runtime."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        assert_acyclic_graph(MODULE_DEPENDENCY_GRAPH)

        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self.config_dir = Path(config_dir) if config_dir is not None else default_config_dir()
        self.sample_dir = Path(sample_dir) if sample_dir is not None else default_sample_dir()

        self.recall_config = load_json_file(self.config_dir / "breeder_recall_weights.json")
        self.policy_bootstrap = load_json_file(self.config_dir / "embargo_quarantine_policies.json")
        raw_catalog = load_json_file(self.sample_dir / "breeding_yard_queens.json")

        self.hub = PolicyInvalidationRegistry()
        self.wal_store = ApiaryWalStore(self.db_path)

        self.req_lex = ApiaryReqLexService()
        self.default_catalog = self.req_lex.parse_catalog(raw_catalog)
        self.tri_hit = BreederTriHitService(self.recall_config)
        self.ban_store = ApiaryBanStoreService(self.wal_store, self.hub, self.policy_bootstrap)
        self.mite_gate = MiteZoneGateService(self.hub)
        self.debias_cal = QueenDebiasCalService(self.hub, self.recall_config)
        self.quota_mix = CageQuotaMixService()
        self.audit_book = QueenAuditBookService(self.wal_store, self.hub)

        cold_policy_path = self.config_dir / "cold_start_trial_policy.json"
        self.cold_trial_policy = (
            load_trial_policy(cold_policy_path) if cold_policy_path.is_file() else load_trial_policy(None)
        )
        self.cold_trial = ColdStartTrialService(
            wal_store=self.wal_store,
            ban_store=self.ban_store,
            invalidation_hub=self.hub,
            trial_policy=self.cold_trial_policy,
            request_parser=self.req_lex,
        )

    def execute_cold_start_trial(self, request_payload: Mapping[str, Any]) -> dict[str, Any]:
        """Process a heat-embargo replenishment order whose pool is cold-start yards."""
        return self.cold_trial.submit_order(request_payload)

    def reissue_cold_trial(
        self,
        order_id: str,
        *,
        reason: str = "operator_reissue",
        operator: str = "cold-trial-operator",
    ) -> dict[str, Any]:
        """Append a faithful re-issue revision while preserving every prior sheet."""
        return self.cold_trial.reissue_order(order_id, reason=reason, operator=operator)

    def query_cold_trial_order(self, order_id: str) -> dict[str, Any]:
        return self.cold_trial.get_order(order_id)

    def list_cold_trial_orders(self, limit: int = 50) -> dict[str, Any]:
        return self.cold_trial.list_orders(limit=limit)

    def execute_recall(
        self,
        request_payload: Mapping[str, Any],
        catalog_override: Sequence[Mapping[str, Any]] | None = None,
        strict_ood: bool = False,
    ) -> dict[str, Any]:
        # The recall intake also receives heat-embargo replenishment orders whose
        # candidate pool is exclusively unverified cold-start yards. Route those to
        # the evidence-adjudicated trial flow instead of the historical-prior path.
        if is_cold_start_payload(request_payload):
            return self.execute_cold_start_trial(request_payload)

        normalized_req = self.req_lex.parse_request(request_payload)
        catalog = self.req_lex.parse_catalog(catalog_override) if catalog_override is not None else self.default_catalog
        active_policy = self.ban_store.get_active_policy()

        tri_report = self.tri_hit.recall(normalized_req, catalog)
        gate_report = self.mite_gate.evaluate(normalized_req, tri_report.candidates, active_policy)
        calibrated_pool = self.debias_cal.calibrate_pool(
            normalized_req,
            gate_report.eligible_candidates,
            active_policy,
            strict_ood=strict_ood,
        )
        allocation_plan = self.quota_mix.allocate(
            request_id=normalized_req.request_id,
            candidates=calibrated_pool.candidates,
            target_queens=normalized_req.target_queens,
        )

        if calibrated_pool.ood_rejected:
            overall_status = "OOD_REJECTED"
        elif tri_report.status_code != "OK":
            overall_status = tri_report.status_code
        elif gate_report.status_code != "OK":
            overall_status = gate_report.status_code
        else:
            overall_status = allocation_plan.status_code

        audit_rec = self.audit_book.record(
            request_id=normalized_req.request_id,
            apiary_name=normalized_req.apiary_name,
            destination_region=normalized_req.destination_region,
            policy_version=active_policy.version,
            config_hash=active_policy.config_hash,
            status_code=overall_status,
            target_queens=normalized_req.target_queens,
            gate_report=gate_report,
            calibrated_pool=calibrated_pool,
            allocation_plan=allocation_plan,
        )

        return {
            "status_code": overall_status,
            "policy_version": active_policy.version,
            "config_hash": active_policy.config_hash,
            "request": normalized_req.to_dict(),
            "tri_path_recall": tri_report.to_dict(),
            "embargo_gate": gate_report.to_dict(),
            "calibrated_pool": calibrated_pool.to_dict(),
            "cage_allocation": allocation_plan.to_dict(),
            "audit_record": audit_rec.to_dict(),
            "hub_diagnostics": self.hub.diagnostics(),
        }

    def publish_ban(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.ban_store.publish(payload).to_dict()

    def rollback_ban(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.ban_store.rollback(payload).to_dict()

    def query_audit(
        self,
        request_id: str | None = None,
        config_hash: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self.audit_book.query(
            request_id=request_id,
            config_hash=config_hash,
            limit=limit,
        ).to_dict()

    def run_batch_file(self, filename: str, strict_ood: bool = False) -> dict[str, Any]:
        requests = load_json_file(self.sample_dir / filename)
        if not isinstance(requests, list):
            raise ApiaryValidationError("QBR_INVALID_SAMPLE_BATCH", f"{filename} must contain a JSON array", {})
        results = [self.execute_recall(req, strict_ood=strict_ood) for req in requests]
        return {
            "sample_file": filename,
            "processed_count": len(results),
            "active_policy_version": self.ban_store.get_active_policy().version,
            "active_config_hash": self.hub.active_hash,
            "results": results,
        }


def _load_json_arg(inline_json: str | None, file_path: str | None, label: str) -> dict[str, Any]:
    if inline_json:
        try:
            parsed = json.loads(inline_json)
        except json.JSONDecodeError as exc:
            raise ApiaryValidationError("QBR_JSON_PARSE_FAILED", f"Invalid JSON for {label}", {"reason": str(exc)}) from exc
    elif file_path:
        parsed = load_json_file(file_path)
    else:
        raise ApiaryValidationError("QBR_MISSING_INPUT", f"Provide either inline JSON or file path for {label}", {})
    if not isinstance(parsed, dict):
        raise ApiaryValidationError("QBR_MALFORMED_REQUEST", f"{label} JSON must be an object", {})
    return parsed


def _load_cold_batch(path: Path) -> list[dict[str, Any]]:
    parsed = load_json_file(path)
    if isinstance(parsed, list):
        orders = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("orders"), list):
        orders = parsed["orders"]
    else:
        raise ApiaryValidationError(
            "QBR_CS_INVALID_BATCH",
            f"{path} must contain a JSON array of orders or an object with an 'orders' array",
            {},
        )
    normalized: list[dict[str, Any]] = []
    for idx, order in enumerate(orders):
        if not isinstance(order, dict):
            raise ApiaryValidationError(
                "QBR_CS_INVALID_BATCH",
                f"batch order[{idx}] must be a JSON object",
                {"index": idx},
            )
        normalized.append(order)
    return normalized


def _run_cold_trial_cli(runtime: QueenRecallRuntime, args: argparse.Namespace) -> dict[str, Any]:
    if args.order_json or args.order_file:
        order_payload = _load_json_arg(args.order_json, args.order_file, "cold-trial order")
        output = runtime.execute_cold_start_trial(order_payload)
        if args.export_json:
            exported = runtime.cold_trial.export_ledger(args.export_json)
            output["exported_json_path"] = str(exported)
        return output

    batch_path = Path(args.batch_file) if args.batch_file else runtime.sample_dir / "cold_start_replenishment.json"
    orders = _load_cold_batch(batch_path)
    results = [runtime.execute_cold_start_trial(order) for order in orders]
    summary = {
        "batch_file": str(batch_path),
        "processed_count": len(results),
        "orders": [
            {
                "order_id": r["order_id"],
                "document_id": r["document_id"],
                "revision": r["revision"],
                "status_code": r["status_code"],
                "shippable": r["shippable"],
                "idempotent_replay": r["idempotent_replay"],
                "allocated_total_cages": r["document"]["totals"]["allocated_total_cages"],
                "approved_count": r["document"]["totals"]["approved_count"],
                "rejected_count": r["document"]["totals"]["rejected_count"],
                "embargo_excluded_count": r["document"]["totals"]["embargo_excluded_count"],
                "content_hash": r["content_hash"],
            }
            for r in results
        ],
        "results": results,
    }
    if args.export_json:
        exported = runtime.cold_trial.export_ledger(args.export_json)
        summary["exported_json_path"] = str(exported)
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="queen-bee-recall",
        description="Honeybee queen multi-path recall and varroa/heatwave embargo CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("demo", "degraded", "recall", "publish", "rollback", "audit"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--db-path", default=None, help="Path to SQLite WAL database")
        cmd.add_argument("--config-dir", default=None, help="Directory containing config JSON files")
        cmd.add_argument("--sample-dir", default=None, help="Directory containing sample_data JSON files")

        if name in ("demo", "degraded"):
            cmd.add_argument("--export-json", default=None, help="Optional path to write atomic JSON audit export")
        elif name == "recall":
            cmd.add_argument("--request-json", default=None, help="Inline JSON breeder recall request")
            cmd.add_argument("--request-file", default=None, help="Path to JSON breeder recall request")
            cmd.add_argument("--strict-ood", action="store_true", help="Raise error on OOD rejection")
        elif name == "publish":
            cmd.add_argument("--payload-json", default=None, help="Inline JSON embargo publish payload")
            cmd.add_argument("--payload-file", default=None, help="Path to JSON embargo publish payload")
        elif name == "rollback":
            cmd.add_argument("--target-version", type=int, required=True, help="Target version to restore")
            cmd.add_argument("--expected-version", type=int, required=True, help="Optimistic lock expected version")
            cmd.add_argument("--reason", default="cli_rollback", help="Rollback audit reason")
        elif name == "audit":
            cmd.add_argument("--request-id", default=None, help="Filter by request_id")
            cmd.add_argument("--config-hash", default=None, help="Filter by config_hash")
            cmd.add_argument("--limit", type=int, default=50, help="Maximum records to return")
            cmd.add_argument("--export-json", default=None, help="Optional path to write atomic JSON audit export")

    cold_trial_cmd = sub.add_parser(
        "cold-trial",
        aliases=(
            "cold-start", "cold_start", "coldstart", "cold-start-trial",
            "cold_trial", "coldtrial", "supplement", "supplement-order",
            "trial-order", "replenishment",
        ),
        help="Adjudicate a cold-start replenishment order (evidence gates, trial quota/window, idempotent result sheet)",
    )
    cold_trial_cmd.add_argument("--db-path", default=None, help="Path to SQLite WAL database")
    cold_trial_cmd.add_argument("--config-dir", default=None, help="Directory containing config JSON files")
    cold_trial_cmd.add_argument("--sample-dir", default=None, help="Directory containing sample_data JSON files")
    cold_trial_cmd.add_argument("--order-json", default=None, help="Inline cold-start order JSON")
    cold_trial_cmd.add_argument("--order-file", default=None, help="Path to a single cold-start order JSON file")
    cold_trial_cmd.add_argument(
        "--batch-file",
        default=None,
        help="Batch JSON file: a list of orders or {'orders': [...]} (default: sample cold_start_replenishment.json)",
    )
    cold_trial_cmd.add_argument("--export-json", default=None, help="Optional path to write the cold-trial ledger snapshot")

    cold_reissue_cmd = sub.add_parser("cold-reissue", help="Re-issue a cold-trial result document as a new revision")
    cold_reissue_cmd.add_argument("--db-path", default=None, help="Path to SQLite WAL database")
    cold_reissue_cmd.add_argument("--config-dir", default=None, help="Directory containing config JSON files")
    cold_reissue_cmd.add_argument("--sample-dir", default=None, help="Directory containing sample_data JSON files")
    cold_reissue_cmd.add_argument("--order-id", required=True, help="Order id to re-issue")
    cold_reissue_cmd.add_argument("--reason", default="operator_reissue", help="Reissue reason recorded in the revision chain")
    cold_reissue_cmd.add_argument("--operator", default="cold-trial-operator", help="Operator performing the reissue")

    cold_ledger_cmd = sub.add_parser("cold-ledger", help="Query cold-trial orders, revision chain and cage reservations")
    cold_ledger_cmd.add_argument("--db-path", default=None, help="Path to SQLite WAL database")
    cold_ledger_cmd.add_argument("--config-dir", default=None, help="Directory containing config JSON files")
    cold_ledger_cmd.add_argument("--sample-dir", default=None, help="Directory containing sample_data JSON files")
    cold_ledger_cmd.add_argument("--order-id", default=None, help="Filter by order id (returns current sheet + chain)")
    cold_ledger_cmd.add_argument("--limit", type=int, default=50, help="Maximum orders to return")
    cold_ledger_cmd.add_argument("--export-json", default=None, help="Optional path to write the cold-trial ledger snapshot")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    command_aliases = {
        "cold-start": "cold-trial",
        "cold_start": "cold-trial",
        "coldstart": "cold-trial",
        "cold-start-trial": "cold-trial",
        "cold_trial": "cold-trial",
        "coldtrial": "cold-trial",
        "supplement": "cold-trial",
        "supplement-order": "cold-trial",
        "trial-order": "cold-trial",
        "replenishment": "cold-trial",
    }
    if args.command in command_aliases:
        args.command = command_aliases[args.command]
    try:
        runtime = QueenRecallRuntime(
            db_path=args.db_path,
            config_dir=args.config_dir,
            sample_dir=args.sample_dir,
        )
        if args.command == "demo":
            output = runtime.run_batch_file("apiary_requests_nominal.json")
            if args.export_json:
                exported = runtime.audit_book.export_json(args.export_json)
                output["exported_json_path"] = str(exported)
        elif args.command == "degraded":
            output = runtime.run_batch_file("apiary_requests_degraded.json", strict_ood=False)
            if args.export_json:
                exported = runtime.audit_book.export_json(args.export_json)
                output["exported_json_path"] = str(exported)
        elif args.command == "recall":
            req_payload = _load_json_arg(args.request_json, args.request_file, "recall request")
            output = runtime.execute_recall(req_payload, strict_ood=bool(args.strict_ood))
        elif args.command == "publish":
            pub_payload = _load_json_arg(args.payload_json, args.payload_file, "publish policy")
            output = runtime.publish_ban(pub_payload)
        elif args.command == "rollback":
            output = runtime.rollback_ban(
                {
                    "target_version": args.target_version,
                    "expected_version": args.expected_version,
                    "reason": args.reason,
                }
            )
        elif args.command == "audit":
            output = runtime.query_audit(
                request_id=args.request_id,
                config_hash=args.config_hash,
                limit=args.limit,
            )
            if args.export_json:
                exported = runtime.audit_book.export_json(args.export_json)
                output["exported_json_path"] = str(exported)
        elif args.command == "cold-trial":
            output = _run_cold_trial_cli(runtime, args)
        elif args.command == "cold-reissue":
            output = runtime.reissue_cold_trial(
                args.order_id,
                reason=args.reason,
                operator=args.operator,
            )
        elif args.command == "cold-ledger":
            if args.order_id:
                output = runtime.query_cold_trial_order(args.order_id)
            else:
                output = runtime.list_cold_trial_orders(limit=args.limit)
            if args.export_json:
                exported = runtime.cold_trial.export_ledger(args.export_json)
                output["exported_json_path"] = str(exported)
        else:
            raise ApiaryValidationError("QBR_UNKNOWN_COMMAND", f"Unknown CLI command: {args.command}", {})

        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except QueenRecallError as exc:
        print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
