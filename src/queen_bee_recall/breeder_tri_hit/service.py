"""Public facade service for three-path breeder queen recall and evaluation."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot, NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import OfflineRecallEvalSummary, TriPathRecallReport
from queen_bee_recall.breeder_tri_hit.tri_recall_fusion import evaluate_recall_ndcg_safe, fuse_tri_path_recall
from queen_bee_recall.core import ApiaryValidationError


class BreederTriHitService:
    """Executes heterogeneous three-path queen recall and offline metric evaluation."""

    def __init__(self, recall_config: Mapping[str, Any] | None = None) -> None:
        self._config = dict(recall_config or {})

    def recall(
        self,
        request: NormalizedBreederRequest,
        catalog: Sequence[BreedingQueenLot],
        raw_score_multipliers: Mapping[str, float] | None = None,
    ) -> TriPathRecallReport:
        if not isinstance(catalog, Sequence):
            raise ApiaryValidationError("QBR_INVALID_CATALOG", "Catalog must be a sequence of lots", {})
        return fuse_tri_path_recall(
            request=request,
            catalog=catalog,
            config=self._config,
            raw_score_multipliers=raw_score_multipliers,
        )

    def evaluate_offline(
        self,
        query_results: Sequence[tuple[str, Sequence[str], Sequence[str]]],
        k: int = 5,
    ) -> OfflineRecallEvalSummary:
        return evaluate_recall_ndcg_safe(query_results=query_results, k=k)

    def top_lot_ids(self, report: TriPathRecallReport, limit: int = 5) -> list[str]:
        if limit <= 0:
            return []
        return [cand.lot.lot_id for cand in report.candidates[:limit]]
