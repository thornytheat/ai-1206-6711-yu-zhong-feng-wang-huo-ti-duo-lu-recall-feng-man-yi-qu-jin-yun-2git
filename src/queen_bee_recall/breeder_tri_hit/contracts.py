"""Contracts for three-path queen recall fusion and offline evaluation metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot


@dataclass(frozen=True)
class PathScoreDiagnostic:
    """Raw scores, per-path ranks, and quantile-calibrated values for one lot."""

    trait_bm25_raw: float
    climate_cosine_raw: float
    transit_proximity_raw: float
    trait_rank: int
    climate_rank: int
    transit_rank: int
    rrf_score: float
    quantile_fused_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "trait_bm25_raw": round(self.trait_bm25_raw, 6),
            "climate_cosine_raw": round(self.climate_cosine_raw, 6),
            "transit_proximity_raw": round(self.transit_proximity_raw, 6),
            "trait_rank": self.trait_rank,
            "climate_rank": self.climate_rank,
            "transit_rank": self.transit_rank,
            "rrf_score": round(self.rrf_score, 8),
            "quantile_fused_score": round(self.quantile_fused_score, 8),
        }


@dataclass(frozen=True)
class RecalledQueenCandidate:
    """Single fused breeding yard queen lot candidate."""

    lot: BreedingQueenLot
    fused_score: float
    fusion_rank: int
    diagnostics: PathScoreDiagnostic

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot.lot_id,
            "yard_name": self.lot.yard_name,
            "yard_region": self.lot.yard_region,
            "subspecies": self.lot.subspecies,
            "mating_line": self.lot.mating_line,
            "fused_score": round(self.fused_score, 8),
            "fusion_rank": self.fusion_rank,
            "diagnostics": self.diagnostics.to_dict(),
        }


@dataclass(frozen=True)
class TriPathRecallReport:
    """Full three-path recall output with explicit empty-pool status codes."""

    request_id: str
    status_code: str
    candidates: tuple[RecalledQueenCandidate, ...]
    total_catalog_lots: int
    filtered_out_count: int
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status_code": self.status_code,
            "total_catalog_lots": self.total_catalog_lots,
            "filtered_out_count": self.filtered_out_count,
            "recalled_count": len(self.candidates),
            "candidates": [cand.to_dict() for cand in self.candidates],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class OfflineRecallEvalSummary:
    """Offline Recall@K / NDCG@K summary guarding empty-positive ground truth."""

    k: int
    total_queries: int
    evaluated_queries: int
    empty_positive_queries: int
    mean_recall_at_k: float
    mean_ndcg_at_k: float
    per_query_status: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "evaluated_queries": self.evaluated_queries,
            "empty_positive_queries": self.empty_positive_queries,
            "mean_recall_at_k": round(self.mean_recall_at_k, 6),
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "per_query_status": list(self.per_query_status),
        }
