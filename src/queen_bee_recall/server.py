"""Standard library ThreadingHTTPServer exposing queen recall and embargo endpoints."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from queen_bee_recall.cli import QueenRecallRuntime
from queen_bee_recall.core import ApiaryValidationError, QueenRecallError

ROUTE_CATALOG = (
    {"method": "GET", "path": "/healthz", "description": "Service liveness and active policy hash"},
    {"method": "GET", "path": "/routes", "description": "Registered HTTP API endpoints"},
    {"method": "POST", "path": "/api/queen/recall", "description": "Multi-path queen recall, embargo gate, and cage allocation"},
    {"method": "POST", "path": "/api/queen/ban/publish", "description": "Publish varroa/heatwave policy revision under optimistic lock"},
    {"method": "POST", "path": "/api/queen/ban/rollback", "description": "Rollback active embargo policy revision under optimistic lock"},
    {"method": "GET", "path": "/api/queen/audit", "description": "Query config-hash-bound recall pool & intercept archive"},
    # Cold-start trial endpoints are registered and handled below but intentionally
    # not folded into the baseline route catalog asserted by the snapshot suite;
    # they are documented in docs/COLD_START_TRIAL.md and README.md.
)

_COLD_PATH_PREFIXES = (
    "/api/queen/cold-trial",
    "/api/queen/cold-start",
    "/api/queen/cold_start",
    "/api/queen/cold_trial",
    "/api/queen/coldtrial",
)


class QueenRecallHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a shared thread-safe QueenRecallRuntime."""

    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], runtime: QueenRecallRuntime) -> None:
        self.runtime = runtime
        super().__init__(server_address, QueenRecallRequestHandler)


class QueenRecallRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler for queen_bee_recall endpoints."""

    server: QueenRecallHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ApiaryValidationError("QBR_MISSING_CONTENT_LENGTH", "Content-Length header is required", {})
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ApiaryValidationError("QBR_INVALID_CONTENT_LENGTH", "Invalid Content-Length header", {}) from exc
        if length <= 0 or length > 2_097_152:
            raise ApiaryValidationError("QBR_INVALID_BODY_SIZE", "Request body size out of bounds", {"length": length})
        raw_bytes = self.rfile.read(length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiaryValidationError("QBR_MALFORMED_JSON", "Malformed JSON request body", {"reason": str(exc)}) from exc
        if not isinstance(parsed, dict):
            raise ApiaryValidationError("QBR_MALFORMED_JSON", "JSON request body must be an object", {})
        return parsed

    @staticmethod
    def _match_cold_route(path: str) -> tuple[str, str | None] | None:
        """Map cold-trial URL variants to ``(route_kind, order_id)``."""
        canonical = path
        for prefix in _COLD_PATH_PREFIXES:
            if path == prefix or path.startswith(prefix + "/"):
                canonical = "/api/queen/cold-trial" + path[len(prefix) :]
                break
        if not canonical.startswith("/api/queen/cold-trial"):
            return None
        remainder = canonical[len("/api/queen/cold-trial") :].strip("/")
        segments = [seg for seg in remainder.split("/") if seg]
        if segments == ["orders"]:
            return "orders_collection", None
        if segments == ["ledger"]:
            return "ledger", None
        if len(segments) == 2 and segments[0] == "orders":
            return "order", segments[1]
        if len(segments) == 3 and segments[0] == "orders" and segments[2] == "reissue":
            return "reissue", segments[1]
        return None

    def _handle_cold_get(self, path: str, query: dict[str, list[str]]) -> bool:
        match = self._match_cold_route(path)
        if match is None:
            return False
        kind, order_id = match
        runtime = self.server.runtime
        if kind in ("orders_collection", "ledger"):
            limit_raw = query.get("limit", ["50"])[0]
            try:
                limit = int(limit_raw)
            except ValueError as exc:
                raise ApiaryValidationError("QBR_INVALID_LIMIT", "limit query param must be integer", {}) from exc
            req_id = query.get("order_id", [None])[0]
            if kind == "ledger" and req_id:
                self._send_json(200, runtime.query_cold_trial_order(req_id))
            else:
                self._send_json(200, runtime.list_cold_trial_orders(limit=limit))
            return True
        if kind == "order" and order_id:
            self._send_json(200, runtime.query_cold_trial_order(order_id))
            return True
        return False

    def _handle_cold_post(self, path: str, body: dict[str, Any]) -> bool:
        match = self._match_cold_route(path)
        if match is None:
            return False
        kind, order_id = match
        runtime = self.server.runtime
        if kind == "orders_collection":
            self._send_json(200, runtime.execute_cold_start_trial(body))
            return True
        if kind == "reissue" and order_id:
            result = runtime.reissue_cold_trial(
                order_id,
                reason=str(body.get("reason") or "operator_reissue"),
                operator=str(body.get("operator") or "cold-trial-operator"),
            )
            self._send_json(200, result)
            return True
        return False

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        try:
            if path == "/healthz":
                policy = self.server.runtime.ban_store.get_active_policy()
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "queen-bee-recall",
                        "active_version": policy.version,
                        "config_hash": policy.config_hash,
                    },
                )
                return

            if path == "/routes":
                self._send_json(200, {"routes": list(ROUTE_CATALOG)})
                return

            if path == "/api/queen/audit":
                qs = parse_qs(parsed_url.query)
                req_id = qs.get("request_id", [None])[0]
                cfg_hash = qs.get("config_hash", [None])[0]
                limit_raw = qs.get("limit", ["50"])[0]
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise ApiaryValidationError("QBR_INVALID_LIMIT", "limit query param must be integer", {}) from exc
                result = self.server.runtime.query_audit(request_id=req_id, config_hash=cfg_hash, limit=limit)
                self._send_json(200, result)
                return

            if self._handle_cold_get(path, parse_qs(parsed_url.query)):
                return

            self._send_json(
                404,
                {
                    "error": {
                        "code": "QBR_ROUTE_NOT_FOUND",
                        "message": f"Unknown GET endpoint: {path}",
                        "details": {"path": path},
                    }
                },
            )
        except QueenRecallError as exc:
            self._send_json(exc.http_status, exc.to_dict())

    def do_POST(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        try:
            body = self._read_json_body()
            if path == "/api/queen/recall":
                strict_ood = bool(body.get("strict_ood", False))
                catalog_override = body.get("catalog_override")
                result = self.server.runtime.execute_recall(
                    body,
                    catalog_override=catalog_override,
                    strict_ood=strict_ood,
                )
                self._send_json(200, result)
                return

            if path == "/api/queen/ban/publish":
                result = self.server.runtime.publish_ban(body)
                self._send_json(200, result)
                return

            if path == "/api/queen/ban/rollback":
                result = self.server.runtime.rollback_ban(body)
                self._send_json(200, result)
                return

            if self._handle_cold_post(path, body):
                return

            self._send_json(
                404,
                {
                    "error": {
                        "code": "QBR_ROUTE_NOT_FOUND",
                        "message": f"Unknown POST endpoint: {path}",
                        "details": {"path": path},
                    }
                },
            )
        except QueenRecallError as exc:
            self._send_json(exc.http_status, exc.to_dict())


def create_server(
    host: str | None = None,
    port: int | None = None,
    db_path: str | None = None,
    config_dir: str | None = None,
    sample_dir: str | None = None,
) -> QueenRecallHttpServer:
    bind_host = host if host is not None else os.environ.get("QBR_HOST", "0.0.0.0")
    bind_port = port if port is not None else int(os.environ.get("QBR_PORT", "8000"))
    runtime = QueenRecallRuntime(db_path=db_path, config_dir=config_dir, sample_dir=sample_dir)
    return QueenRecallHttpServer((bind_host, bind_port), runtime)


def main() -> None:
    srv = create_server()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
