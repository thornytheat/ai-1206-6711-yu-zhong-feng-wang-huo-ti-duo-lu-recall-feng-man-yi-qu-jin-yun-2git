"""SQLite WAL optimistic-locked policy version ledger and window validator."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_ban_store.contracts import (
    ActiveEmbargoPolicy,
    EmbargoRuleSpec,
    PolicyMutationResult,
)
from queen_bee_recall.core import (
    ApiaryPolicyError,
    ApiaryValidationError,
    ApiaryWalStore,
    PolicyInvalidationRegistry,
    assert_acyclic_graph,
    compute_config_hash,
    parse_utc_timestamp,
)

DEFAULT_RULE_PRECEDENCE: dict[str, int] = {
    "varroa_quarantine": 100,
    "heatwave_embargo": 80,
    "queen_age_limit": 60,
    "transit_duration_cap": 40,
    "default_clearance": 0,
}

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS embargo_policy_revisions (
        version INTEGER PRIMARY KEY,
        config_hash TEXT NOT NULL,
        operator_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        published_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS embargo_policy_pointer (
        pointer_id INTEGER PRIMARY KEY CHECK (pointer_id = 1),
        active_version INTEGER NOT NULL,
        updated_at_utc TEXT NOT NULL,
        FOREIGN KEY (active_version) REFERENCES embargo_policy_revisions(version)
    )
    """,
)


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_rules(
    raw_rules: Sequence[Mapping[str, Any]],
    precedence_map: Mapping[str, int],
) -> tuple[EmbargoRuleSpec, ...]:
    if not isinstance(raw_rules, Sequence) or isinstance(raw_rules, (str, bytes)):
        raise ApiaryValidationError("QBR_INVALID_RULES_LIST", "active_rules must be a list", {})
    parsed: list[EmbargoRuleSpec] = []
    dep_graph: dict[str, list[str]] = {}
    for item in raw_rules:
        if not isinstance(item, Mapping):
            raise ApiaryValidationError("QBR_INVALID_RULE_ITEM", "Each rule must be a mapping", {})
        rule_id = str(item.get("rule_id", "")).strip()
        rule_type = str(item.get("rule_type", "")).strip()
        if not rule_id or rule_type not in precedence_map:
            raise ApiaryValidationError(
                "QBR_INVALID_RULE_SPEC",
                f"Invalid rule_id or unsupported rule_type '{rule_type}'",
                {"rule_id": rule_id, "rule_type": rule_type},
            )
        start_dt = parse_utc_timestamp(str(item.get("effective_start_utc", "")))
        end_dt = parse_utc_timestamp(str(item.get("effective_end_utc", "")))
        if end_dt <= start_dt:
            raise ApiaryValidationError(
                "QBR_INVALID_RULE_WINDOW",
                f"Rule '{rule_id}' must satisfy effective_end_utc > effective_start_utc",
                {"rule_id": rule_id},
            )
        priority = int(item.get("priority", precedence_map[rule_type]))
        regions = tuple(sorted({str(r).strip().upper() for r in item.get("regions", ()) if str(r).strip()}))
        threshold = float(item.get("threshold_value", 0.0))
        deps = tuple(str(d).strip() for d in item.get("depends_on", ()) if str(d).strip())
        dep_graph[rule_id] = list(deps)
        parsed.append(
            EmbargoRuleSpec(
                rule_id=rule_id,
                rule_type=rule_type,
                priority=priority,
                regions=regions,
                threshold_value=threshold,
                effective_start_utc=start_dt.isoformat().replace("+00:00", "Z"),
                effective_end_utc=end_dt.isoformat().replace("+00:00", "Z"),
                description=str(item.get("description", "")),
                depends_on=deps,
            )
        )

    assert_acyclic_graph(dep_graph)
    _check_duplicate_rule_windows(parsed)
    return tuple(sorted(parsed, key=lambda r: (-r.priority, r.rule_id)))


def _check_duplicate_rule_windows(rules: Sequence[EmbargoRuleSpec]) -> None:
    """Reject two distinct rules sharing the same rule_id whose half-open windows overlap."""
    by_id: dict[str, list[tuple[datetime, datetime]]] = {}
    for rule in rules:
        s_dt = parse_utc_timestamp(rule.effective_start_utc)
        e_dt = parse_utc_timestamp(rule.effective_end_utc)
        existing = by_id.setdefault(rule.rule_id, [])
        for prev_s, prev_e in existing:
            if s_dt < prev_e and prev_s < e_dt:
                raise ApiaryPolicyError(
                    "QBR_CONFLICTING_WINDOW",
                    f"Overlapping effective windows detected for rule_id '{rule.rule_id}'",
                    {"rule_id": rule.rule_id},
                )
        existing.append((s_dt, e_dt))


def _canonical_policy_dict(payload: Mapping[str, Any]) -> dict[str, Any]:
    precedence = dict(DEFAULT_RULE_PRECEDENCE)
    if isinstance(payload.get("rule_precedence"), Mapping):
        for k, v in payload["rule_precedence"].items():
            precedence[str(k)] = int(v)

    rules = _parse_rules(payload.get("active_rules", ()), precedence)
    varroa_regions = sorted({str(r).strip().upper() for r in payload.get("varroa_quarantine_regions", ()) if str(r).strip()})
    heat_regions = sorted({str(r).strip().upper() for r in payload.get("heatwave_embargo_regions", ()) if str(r).strip()})

    varroa_pct = float(payload.get("varroa_mite_load_threshold_pct", 2.0))
    heat_c = float(payload.get("heatwave_max_ambient_c", 36.0))
    max_age = int(payload.get("max_queen_age_days", 45))
    max_transit = float(payload.get("max_transit_hours", 72.0))
    ips_floor = float(payload.get("ips_propensity_floor", 0.05))
    temp_scale = float(payload.get("temperature_scale", 1.35))
    ood_thresh = float(payload.get("energy_ood_threshold", -0.45))

    if varroa_pct < 0.0 or max_age <= 0 or max_transit <= 0.0:
        raise ApiaryValidationError("QBR_INVALID_POLICY_THRESHOLD", "Policy thresholds must be positive", {})
    if not (0.0 < ips_floor <= 1.0):
        raise ApiaryValidationError("QBR_INVALID_IPS_FLOOR", "ips_propensity_floor must be in (0, 1]", {})
    if temp_scale <= 0.0:
        raise ApiaryValidationError("QBR_INVALID_TEMP_SCALE", "temperature_scale must be > 0", {})

    return {
        "varroa_quarantine_regions": varroa_regions,
        "varroa_mite_load_threshold_pct": varroa_pct,
        "heatwave_embargo_regions": heat_regions,
        "heatwave_max_ambient_c": heat_c,
        "max_queen_age_days": max_age,
        "max_transit_hours": max_transit,
        "ips_propensity_floor": ips_floor,
        "temperature_scale": temp_scale,
        "energy_ood_threshold": ood_thresh,
        "rule_precedence": precedence,
        "active_rules": [r.to_dict() for r in rules],
    }


def _policy_from_row(version: int, row: Mapping[str, Any]) -> ActiveEmbargoPolicy:
    body = json.loads(row["payload_json"])
    rules = tuple(
        EmbargoRuleSpec(
            rule_id=r["rule_id"],
            rule_type=r["rule_type"],
            priority=int(r["priority"]),
            regions=tuple(r["regions"]),
            threshold_value=float(r["threshold_value"]),
            effective_start_utc=r["effective_start_utc"],
            effective_end_utc=r["effective_end_utc"],
            description=r.get("description", ""),
            depends_on=tuple(r.get("depends_on", ())),
        )
        for r in body["active_rules"]
    )
    return ActiveEmbargoPolicy(
        version=int(version),
        config_hash=str(row["config_hash"]),
        operator_id=str(row["operator_id"]),
        varroa_quarantine_regions=tuple(body["varroa_quarantine_regions"]),
        varroa_mite_load_threshold_pct=float(body["varroa_mite_load_threshold_pct"]),
        heatwave_embargo_regions=tuple(body["heatwave_embargo_regions"]),
        heatwave_max_ambient_c=float(body["heatwave_max_ambient_c"]),
        max_queen_age_days=int(body["max_queen_age_days"]),
        max_transit_hours=float(body["max_transit_hours"]),
        ips_propensity_floor=float(body["ips_propensity_floor"]),
        temperature_scale=float(body["temperature_scale"]),
        energy_ood_threshold=float(body["energy_ood_threshold"]),
        rule_precedence={str(k): int(v) for k, v in body["rule_precedence"].items()},
        active_rules=rules,
        published_at_utc=str(row["published_at_utc"]),
        reason=str(row["reason"]),
    )


class PolicyLedgerRepository:
    """Manages versioned embargo policies in SQLite WAL with optimistic locking."""

    def __init__(
        self,
        wal_store: ApiaryWalStore,
        invalidation_hub: PolicyInvalidationRegistry,
        bootstrap_payload: Mapping[str, Any],
    ) -> None:
        self._wal = wal_store
        self._hub = invalidation_hub
        self._bootstrap_if_empty(bootstrap_payload)

    def _bootstrap_if_empty(self, bootstrap_payload: Mapping[str, Any]) -> None:
        canonical = _canonical_policy_dict(bootstrap_payload)
        cfg_hash = compute_config_hash(canonical)
        operator_id = str(bootstrap_payload.get("operator_id", "vet-dispatch-lead"))
        now_utc = _utc_now_str()

        with self._wal.begin_immediate() as conn:
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)
            ptr = conn.execute("SELECT active_version FROM embargo_policy_pointer WHERE pointer_id = 1").fetchone()
            if ptr is None:
                initial_version = int(bootstrap_payload.get("initial_version", 1))
                conn.execute(
                    """
                    INSERT INTO embargo_policy_revisions
                    (version, config_hash, operator_id, reason, payload_json, published_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        initial_version,
                        cfg_hash,
                        operator_id,
                        "bootstrap_initial_policy",
                        json.dumps(canonical, sort_keys=True, ensure_ascii=False),
                        now_utc,
                    ),
                )
                conn.execute(
                    "INSERT INTO embargo_policy_pointer (pointer_id, active_version, updated_at_utc) VALUES (1, ?, ?)",
                    (initial_version, now_utc),
                )
                active_hash = cfg_hash
            else:
                row = conn.execute(
                    "SELECT config_hash FROM embargo_policy_revisions WHERE version = ?",
                    (int(ptr["active_version"]),),
                ).fetchone()
                active_hash = str(row["config_hash"])
        self._hub.publish_hash(active_hash)

    def get_active_policy(self) -> ActiveEmbargoPolicy:
        with self._wal.begin_immediate() as conn:
            ptr = conn.execute("SELECT active_version FROM embargo_policy_pointer WHERE pointer_id = 1").fetchone()
            if ptr is None:
                raise ApiaryPolicyError("QBR_POLICY_NOT_INITIALIZED", "No active embargo policy found", {})
            active_ver = int(ptr["active_version"])
            row = conn.execute(
                "SELECT * FROM embargo_policy_revisions WHERE version = ?",
                (active_ver,),
            ).fetchone()
            return _policy_from_row(active_ver, dict(row))

    def list_revisions(self) -> list[dict[str, Any]]:
        with self._wal.begin_immediate() as conn:
            rows = conn.execute(
                "SELECT version, config_hash, operator_id, reason, published_at_utc FROM embargo_policy_revisions ORDER BY version ASC"
            ).fetchall()
            ptr = conn.execute("SELECT active_version FROM embargo_policy_pointer WHERE pointer_id = 1").fetchone()
            active_ver = int(ptr["active_version"]) if ptr else -1
            return [
                {
                    "version": int(r["version"]),
                    "config_hash": str(r["config_hash"]),
                    "operator_id": str(r["operator_id"]),
                    "reason": str(r["reason"]),
                    "published_at_utc": str(r["published_at_utc"]),
                    "is_active": int(r["version"]) == active_ver,
                }
                for r in rows
            ]

    def publish_revision(self, update_payload: Mapping[str, Any]) -> PolicyMutationResult:
        if "expected_version" not in update_payload:
            raise ApiaryValidationError(
                "QBR_MISSING_EXPECTED_VERSION",
                "expected_version is required for optimistic locking",
                {},
            )
        expected_version = update_payload["expected_version"]
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise ApiaryValidationError(
                "QBR_INVALID_EXPECTED_VERSION",
                "expected_version must be an integer",
                {"expected_version": expected_version},
            )

        now_utc = _utc_now_str()
        operator_id = str(update_payload.get("operator_id", "vet-inspector")).strip() or "vet-inspector"
        reason = str(update_payload.get("reason", "quarantine_policy_update")).strip() or "quarantine_policy_update"

        with self._wal.begin_immediate() as conn:
            ptr = conn.execute("SELECT active_version FROM embargo_policy_pointer WHERE pointer_id = 1").fetchone()
            current_version = int(ptr["active_version"])
            if current_version != expected_version:
                raise ApiaryPolicyError(
                    "QBR_STALE_POLICY_VERSION",
                    f"Optimistic lock conflict: expected version {expected_version}, active version is {current_version}",
                    {"expected_version": expected_version, "active_version": current_version},
                )
            cur_row = conn.execute(
                "SELECT payload_json FROM embargo_policy_revisions WHERE version = ?",
                (current_version,),
            ).fetchone()
            merged = json.loads(cur_row["payload_json"])
            for key in (
                "varroa_quarantine_regions",
                "varroa_mite_load_threshold_pct",
                "heatwave_embargo_regions",
                "heatwave_max_ambient_c",
                "max_queen_age_days",
                "max_transit_hours",
                "ips_propensity_floor",
                "temperature_scale",
                "energy_ood_threshold",
                "rule_precedence",
                "active_rules",
            ):
                if key in update_payload:
                    merged[key] = update_payload[key]

            canonical = _canonical_policy_dict(merged)
            cfg_hash = compute_config_hash(canonical)
            max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS max_ver FROM embargo_policy_revisions").fetchone()
            next_version = int(max_row["max_ver"]) + 1
            payload_str = json.dumps(canonical, sort_keys=True, ensure_ascii=False)

            conn.execute(
                """
                INSERT INTO embargo_policy_revisions
                (version, config_hash, operator_id, reason, payload_json, published_at_utc)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (next_version, cfg_hash, operator_id, reason, payload_str, now_utc),
            )
            conn.execute(
                "UPDATE embargo_policy_pointer SET active_version = ?, updated_at_utc = ? WHERE pointer_id = 1",
                (next_version, now_utc),
            )
            new_row = conn.execute(
                "SELECT * FROM embargo_policy_revisions WHERE version = ?",
                (next_version,),
            ).fetchone()
            active_policy = _policy_from_row(next_version, dict(new_row))

        inv_report = self._hub.publish_hash(active_policy.config_hash)
        return PolicyMutationResult(
            action="publish",
            previous_version=current_version,
            active_policy=active_policy,
            invalidation_report=inv_report,
        )

    def rollback_to_version(self, target_version: int, expected_version: int, reason: str = "rollback") -> PolicyMutationResult:
        if isinstance(target_version, bool) or not isinstance(target_version, int) or target_version <= 0:
            raise ApiaryValidationError(
                "QBR_INVALID_TARGET_VERSION",
                "target_version must be a positive integer",
                {"target_version": target_version},
            )
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise ApiaryValidationError(
                "QBR_INVALID_EXPECTED_VERSION",
                "expected_version must be an integer",
                {"expected_version": expected_version},
            )

        now_utc = _utc_now_str()
        with self._wal.begin_immediate() as conn:
            ptr = conn.execute("SELECT active_version FROM embargo_policy_pointer WHERE pointer_id = 1").fetchone()
            current_version = int(ptr["active_version"])
            if current_version != expected_version:
                raise ApiaryPolicyError(
                    "QBR_STALE_POLICY_VERSION",
                    f"Optimistic lock conflict on rollback: expected {expected_version}, active {current_version}",
                    {"expected_version": expected_version, "active_version": current_version},
                )
            target_row = conn.execute(
                "SELECT * FROM embargo_policy_revisions WHERE version = ?",
                (target_version,),
            ).fetchone()
            if target_row is None:
                raise ApiaryPolicyError(
                    "QBR_TARGET_VERSION_MISSING",
                    f"Target policy version {target_version} does not exist",
                    {"target_version": target_version},
                )
            conn.execute(
                "UPDATE embargo_policy_pointer SET active_version = ?, updated_at_utc = ? WHERE pointer_id = 1",
                (target_version, now_utc),
            )
            active_policy = _policy_from_row(target_version, dict(target_row))

        inv_report = self._hub.publish_hash(active_policy.config_hash)
        return PolicyMutationResult(
            action=f"rollback:{reason}",
            previous_version=current_version,
            active_policy=active_policy,
            invalidation_report=inv_report,
        )
