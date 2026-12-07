"""Public facade service for mite-zone and heatwave embargo arbitration with cache invalidation."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy, EmbargoRuleSpec
from queen_bee_recall.apiary_req_lex.contracts import NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import RecalledQueenCandidate
from queen_bee_recall.core import PolicyInvalidationRegistry
from queen_bee_recall.mite_zone_gate.contracts import EmbargoGateReport
from queen_bee_recall.mite_zone_gate.embargo_arbiter import arbitrate_embargo_gate


class MiteZoneGateService:
    """Applies priority-ordered quarantine and thermal embargo rules with config-hash cache."""

    MODULE_NAME = "mite_zone_gate"

    def __init__(self, invalidation_hub: PolicyInvalidationRegistry) -> None:
        self._hub = invalidation_hub
        self._hub.register_module(self.MODULE_NAME)

    def evaluate(
        self,
        request: NormalizedBreederRequest,
        candidates: Sequence[RecalledQueenCandidate],
        policy: ActiveEmbargoPolicy,
        rules_override: Sequence[EmbargoRuleSpec] | None = None,
    ) -> EmbargoGateReport:
        lot_sig = ",".join(c.lot.lot_id for c in candidates)
        cache_key = (
            f"{request.request_id}|{request.destination_region}|{request.forecast_ambient_c}|"
            f"{request.max_transit_hours}|{request.request_time_utc}|{lot_sig}"
        )
        if rules_override is None:
            cached = self._hub.cache_get(self.MODULE_NAME, cache_key)
            if isinstance(cached, EmbargoGateReport) and cached.config_hash == policy.config_hash:
                return replace(cached, cache_hit=True)

        report = arbitrate_embargo_gate(
            request=request,
            candidates=candidates,
            policy=policy,
            rules_override=rules_override,
        )
        if rules_override is None:
            self._hub.cache_set(self.MODULE_NAME, cache_key, report)
        return report
