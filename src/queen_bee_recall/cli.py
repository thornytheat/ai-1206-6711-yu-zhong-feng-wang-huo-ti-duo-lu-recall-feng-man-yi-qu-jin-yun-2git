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

    def execute_recall(
        self,
        request_payload: Mapping[str, Any],
        catalog_override: Sequence[Mapping[str, Any]] | None = None,
        strict_ood: bool = False,
    ) -> dict[str, Any]:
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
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
        else:
            raise ApiaryValidationError("QBR_UNKNOWN_COMMAND", f"Unknown CLI command: {args.command}", {})

        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except QueenRecallError as exc:
        print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
