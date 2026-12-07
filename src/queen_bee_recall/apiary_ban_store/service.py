"""Public facade service for versioned varroa/heatwave policy mutations."""

from __future__ import annotations

from typing import Any, Mapping

from queen_bee_recall.apiary_ban_store.contracts import ActiveEmbargoPolicy, PolicyMutationResult
from queen_bee_recall.apiary_ban_store.policy_ledger import PolicyLedgerRepository
from queen_bee_recall.core import ApiaryValidationError, ApiaryWalStore, PolicyInvalidationRegistry


class ApiaryBanStoreService:
    """Publishes and rolls back embargo rules under WAL optimistic locking."""

    def __init__(
        self,
        wal_store: ApiaryWalStore,
        invalidation_hub: PolicyInvalidationRegistry,
        bootstrap_policy: Mapping[str, Any],
    ) -> None:
        self._hub = invalidation_hub
        self._repo = PolicyLedgerRepository(wal_store, invalidation_hub, bootstrap_policy)

    def get_active_policy(self) -> ActiveEmbargoPolicy:
        return self._repo.get_active_policy()

    def list_revisions(self) -> list[dict[str, Any]]:
        return self._repo.list_revisions()

    def publish(self, payload: Mapping[str, Any]) -> PolicyMutationResult:
        if not isinstance(payload, Mapping):
            raise ApiaryValidationError("QBR_MALFORMED_POLICY_PAYLOAD", "Publish payload must be a JSON object", {})
        return self._repo.publish_revision(payload)

    def rollback(self, payload: Mapping[str, Any]) -> PolicyMutationResult:
        if not isinstance(payload, Mapping):
            raise ApiaryValidationError("QBR_MALFORMED_ROLLBACK_PAYLOAD", "Rollback payload must be a JSON object", {})
        if "target_version" not in payload or "expected_version" not in payload:
            raise ApiaryValidationError(
                "QBR_MISSING_ROLLBACK_FIELDS",
                "Rollback requires target_version and expected_version",
                {},
            )
        return self._repo.rollback_to_version(
            target_version=payload["target_version"],
            expected_version=payload["expected_version"],
            reason=str(payload.get("reason", "operator_rollback")),
        )

    def hub_diagnostics(self) -> dict[str, Any]:
        return self._hub.diagnostics()
