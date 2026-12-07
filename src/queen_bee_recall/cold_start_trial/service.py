"""Public facade for cold-start trial adjudication with order-level idempotency.

The service is the single entry point used by the runtime, CLI and HTTP layer:

* ``submit_order`` is idempotent on ``order_id``: a retry with the same payload
  replays the stored result document and its cage reservations; it never creates
  a second document or reservation set. A reused ``order_id`` with a different
  payload hash raises ``QBR_COLD_TRIAL_IDEMPOTENCY_CONFLICT`` (409).
* ``reissue_order`` appends a new revision that faithfully re-prints the original
  conclusion (same content hash, allocations and rule bindings); the previous
  document stays in the append-only ledger and is reachable through the chain.
* Rule publish/rollback only changes the *active* policy for future orders; every
  stored document keeps its bound policy snapshot and remains the operative result.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_ban_store.service import ApiaryBanStoreService
from queen_bee_recall.apiary_req_lex.service import ApiaryReqLexService
from queen_bee_recall.core import ApiaryWalStore, PolicyInvalidationRegistry, compute_config_hash
from queen_bee_recall.cold_start_trial.contracts import (
    ColdTrialIdempotencyConflictError,
    ColdTrialOrderNotFoundError,
    ISSUE_KIND_REISSUE,
)
from queen_bee_recall.cold_start_trial.document_ledger import ColdTrialDocumentLedger
from queen_bee_recall.cold_start_trial.policy import load_trial_policy, trial_policy_hash
from queen_bee_recall.cold_start_trial.trial_adjudicator import (
    adjudicate_cold_start_order,
    parse_cold_start_order_payload,
)


class ColdStartTrialService:
    """Adjudicates cold-start replenishment orders and owns their result ledger."""

    MODULE_NAME = "cold_start_trial"

    def __init__(
        self,
        wal_store: ApiaryWalStore,
        ban_store: ApiaryBanStoreService,
        invalidation_hub: PolicyInvalidationRegistry | None = None,
        trial_policy: Mapping[str, Any] | str | Path | None = None,
        request_parser: ApiaryReqLexService | None = None,
    ) -> None:
        self._wal = wal_store
        self._ban_store = ban_store
        self._hub = invalidation_hub
        self._policy = load_trial_policy(trial_policy)
        self._trial_rule_hash = trial_policy_hash(self._policy)
        self._req_lex = request_parser or ApiaryReqLexService()
        self._ledger = ColdTrialDocumentLedger(wal_store)
        # The cold-trial flow never caches adjudication results: every new order
        # reads the active embargo policy live and every stored document is an
        # immutable snapshot. Registering a cache bucket here would (incorrectly)
        # enlarge the cross-module invalidation report owned by the recall path.

    @property
    def policy(self) -> dict[str, Any]:
        return copy.deepcopy(self._policy)

    @property
    def trial_rule_hash(self) -> str:
        return self._trial_rule_hash

    @property
    def ledger(self) -> ColdTrialDocumentLedger:
        return self._ledger

    # --- core operations ----------------------------------------------------

    def submit_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Adjudicate a replenishment order, returning the one result document.

        Repeated calls with the same ``order_id`` + payload are safe retries and
        return the stored document without new cage occupancy.
        """
        if not isinstance(payload, Mapping):
            from queen_bee_recall.core import ApiaryValidationError

            raise ApiaryValidationError("QBR_MALFORMED_JSON", "Cold-trial order payload must be a JSON object", {})

        order_input = parse_cold_start_order_payload(payload, self._req_lex)
        order_id = order_input.order_id
        payload_hash = compute_config_hash(dict(payload))

        existing_meta = self._ledger.get_order_meta(order_id)
        if existing_meta is not None:
            if str(existing_meta["payload_hash"]) != payload_hash:
                raise ColdTrialIdempotencyConflictError(
                    "QBR_COLD_TRIAL_IDEMPOTENCY_CONFLICT",
                    f"order_id '{order_id}' was already submitted with a different payload",
                    {
                        "order_id": order_id,
                        "previous_payload_hash": str(existing_meta["payload_hash"]),
                        "current_payload_hash": payload_hash,
                        "current_document_id": str(existing_meta["current_document_id"]),
                    },
                )
            document = self._ledger.get_current_document(order_id)
            reservations = self._ledger.list_reservations(order_id)
            return self._build_view(
                document=document,
                reservations=reservations,
                idempotent_replay=True,
                reissue=False,
            )

        active_embargo_policy = self._ban_store.get_active_policy()
        doc = adjudicate_cold_start_order(
            order_input=order_input,
            trial_policy=self._policy,
            embargo_policy=active_embargo_policy,
        )
        document_dict = doc.to_dict()
        reservations = list(document_dict["cage_reservations"])

        created = self._ledger.create_initial_document(
            order_id=order_id,
            payload_hash=payload_hash,
            request_payload=payload,
            document=document_dict,
            reservations=reservations,
        )
        if not created:
            # Concurrent first submission won the race: replay the winner.
            document = self._ledger.get_current_document(order_id)
            reservations = self._ledger.list_reservations(order_id)
            return self._build_view(
                document=document,
                reservations=reservations,
                idempotent_replay=True,
                reissue=False,
            )

        return self._build_view(
            document=document_dict,
            reservations=reservations,
            idempotent_replay=False,
            reissue=False,
        )

    # Semantic aliases used by alternate entry points.
    adjudicate_order = submit_order
    process_order = submit_order
    handle_supplement = submit_order

    def reissue_order(
        self,
        order_id: str,
        *,
        reason: str = "operator_reissue",
        operator: str = "cold-trial-operator",
    ) -> dict[str, Any]:
        """Create a faithful new revision of the order's result document.

        The business conclusion (decisions, quotas, allocations, rule bindings and
        content hash) is copied unchanged; only the revision envelope and reissue
        lineage fields change. No new cage reservations are created.
        """
        order_id = str(order_id).strip()
        meta = self._ledger.get_order_meta(order_id)
        if meta is None:
            raise ColdTrialOrderNotFoundError(
                "QBR_COLD_TRIAL_ORDER_NOT_FOUND",
                f"No cold-trial order exists for order_id '{order_id}'",
                {"order_id": order_id},
            )
        current = self._ledger.get_current_document(order_id)
        if current is None:
            raise ColdTrialOrderNotFoundError(
                "QBR_COLD_TRIAL_DOCUMENT_MISSING",
                f"Current document for order '{order_id}' is unreadable",
                {"order_id": order_id},
            )

        new_revision = int(current["revision"]) + 1
        previous_document_id = str(current["document_id"])
        now_utc = _utc_now_str()
        reissued = copy.deepcopy(current)
        reissued["document_id"] = f"CTD-{order_id}-R{new_revision}"
        reissued["revision"] = new_revision
        reissued["issue_kind"] = ISSUE_KIND_REISSUE
        reissued["reissue_of_document_id"] = previous_document_id
        reissued["reissue_reason"] = str(reason or "operator_reissue")
        reissued["reissue_operator"] = str(operator or "cold-trial-operator")
        reissued["reissued_at_utc"] = now_utc
        # issued_at_utc stays the original issuance time; the reissue wall clock is
        # recorded separately so the original conclusion envelope is preserved.
        reissued["idempotency"] = dict(current["idempotency"])
        reissued["idempotency"]["reissue_count"] = new_revision - 1

        stored = self._ledger.insert_reissue(order_id, reissued)
        reservations = self._ledger.list_reservations(order_id)
        view = self._build_view(
            document=stored,
            reservations=reservations,
            idempotent_replay=False,
            reissue=True,
        )
        view["reissued_from_document_id"] = previous_document_id
        view["reissue_reason"] = reissued["reissue_reason"]
        return view

    def get_order(self, order_id: str) -> dict[str, Any]:
        order_id = str(order_id).strip()
        meta = self._ledger.get_order_meta(order_id)
        if meta is None:
            raise ColdTrialOrderNotFoundError(
                "QBR_COLD_TRIAL_ORDER_NOT_FOUND",
                f"No cold-trial order exists for order_id '{order_id}'",
                {"order_id": order_id},
            )
        document = self._ledger.get_current_document(order_id)
        reservations = self._ledger.list_reservations(order_id)
        return self._build_view(
            document=document,
            reservations=reservations,
            idempotent_replay=True,
            reissue=False,
            meta=meta,
        )

    def list_orders(self, limit: int = 50) -> dict[str, Any]:
        result = self._ledger.list_orders(limit=limit)
        result["trial_policy_version"] = int(self._policy["policy_version"])
        result["trial_rule_hash"] = self._trial_rule_hash
        return result

    def get_revision_history(self, order_id: str) -> dict[str, Any]:
        if self._ledger.get_order_meta(order_id) is None:
            raise ColdTrialOrderNotFoundError(
                "QBR_COLD_TRIAL_ORDER_NOT_FOUND",
                f"No cold-trial order exists for order_id '{order_id}'",
                {"order_id": order_id},
            )
        return {
            "order_id": order_id,
            "revision_chain": self._ledger.revision_chain(order_id),
            "documents": [
                {
                    "document_id": rev["document_id"],
                    "revision": rev["revision"],
                    "issue_kind": rev["issue_kind"],
                    "reissue_of_document_id": rev["reissue_of_document_id"],
                    "content_hash": rev["content_hash"],
                    "document": rev["document"],
                }
                for rev in self._ledger.list_revisions(order_id)
            ],
            "cage_reservations": self._ledger.list_reservations(order_id),
        }

    def export_ledger(self, output_path: str | Path) -> Path:
        return self._ledger.export_snapshot(output_path)

    # --- view assembly ------------------------------------------------------

    def _build_view(
        self,
        *,
        document: Mapping[str, Any] | None,
        reservations: Sequence[Mapping[str, Any]],
        idempotent_replay: bool,
        reissue: bool,
        meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if document is None:
            raise ColdTrialOrderNotFoundError(
                "QBR_COLD_TRIAL_DOCUMENT_MISSING",
                "Result document is unavailable",
                {},
            )
        doc = dict(document)
        order_id = str(doc["order_id"])
        chain = self._ledger.revision_chain(order_id)
        # Flat result-sheet envelope: every field of the shippable document is
        # available at top level (status_code/release_lines/totals/decisions/...),
        # while the canonical sheet remains available under ``document`` and the
        # ledger rows / revision chain are attached as envelope metadata.
        view: dict[str, Any] = dict(doc)
        view.update(
            {
                "document": doc,
                "order_id": order_id,
                "document_id": doc["document_id"],
                "revision": int(doc["revision"]),
                "issue_kind": doc["issue_kind"],
                "status_code": doc["status_code"],
                "shippable": bool(doc["shippable"]),
                "idempotent_replay": bool(idempotent_replay),
                "reissue": bool(reissue),
                "payload_hash": doc["idempotency"]["payload_hash"],
                "content_hash": doc["idempotency"]["content_hash"],
                "reservation_total_cages": sum(int(r["reserved_cages"]) for r in reservations),
                "reservation_count": len(reservations),
                "cage_reservation_records": [dict(r) for r in reservations],
                "revision_chain": chain,
                "order_meta": dict(meta) if meta is not None else self._ledger.get_order_meta(order_id),
                "hub_diagnostics": self._hub.diagnostics() if self._hub is not None else None,
            }
        )
        return view


def _utc_now_str() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
