"""Data contracts for versioned honeybee quarantine and thermal embargo policies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EmbargoRuleSpec:
    """Single shipping restriction rule with fixed precedence and half-open UTC window."""

    rule_id: str
    rule_type: str
    priority: int
    regions: tuple[str, ...]
    threshold_value: float
    effective_start_utc: str
    effective_end_utc: str
    description: str = ""
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_type": self.rule_type,
            "priority": self.priority,
            "regions": list(self.regions),
            "threshold_value": self.threshold_value,
            "effective_start_utc": self.effective_start_utc,
            "effective_end_utc": self.effective_end_utc,
            "description": self.description,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class ActiveEmbargoPolicy:
    """Immutable snapshot of the currently active embargo & calibration policy."""

    version: int
    config_hash: str
    operator_id: str
    varroa_quarantine_regions: tuple[str, ...]
    varroa_mite_load_threshold_pct: float
    heatwave_embargo_regions: tuple[str, ...]
    heatwave_max_ambient_c: float
    max_queen_age_days: int
    max_transit_hours: float
    ips_propensity_floor: float
    temperature_scale: float
    energy_ood_threshold: float
    rule_precedence: dict[str, int]
    active_rules: tuple[EmbargoRuleSpec, ...]
    published_at_utc: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "config_hash": self.config_hash,
            "operator_id": self.operator_id,
            "varroa_quarantine_regions": list(self.varroa_quarantine_regions),
            "varroa_mite_load_threshold_pct": self.varroa_mite_load_threshold_pct,
            "heatwave_embargo_regions": list(self.heatwave_embargo_regions),
            "heatwave_max_ambient_c": self.heatwave_max_ambient_c,
            "max_queen_age_days": self.max_queen_age_days,
            "max_transit_hours": self.max_transit_hours,
            "ips_propensity_floor": self.ips_propensity_floor,
            "temperature_scale": self.temperature_scale,
            "energy_ood_threshold": self.energy_ood_threshold,
            "rule_precedence": dict(self.rule_precedence),
            "active_rules": [rule.to_dict() for rule in self.active_rules],
            "published_at_utc": self.published_at_utc,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PolicyMutationResult:
    """Result returned by publish or rollback mutations with invalidation diagnostics."""

    action: str
    previous_version: int
    active_policy: ActiveEmbargoPolicy
    invalidation_report: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "previous_version": self.previous_version,
            "active_version": self.active_policy.version,
            "config_hash": self.active_policy.config_hash,
            "active_policy": self.active_policy.to_dict(),
            "invalidation_report": dict(self.invalidation_report),
        }
