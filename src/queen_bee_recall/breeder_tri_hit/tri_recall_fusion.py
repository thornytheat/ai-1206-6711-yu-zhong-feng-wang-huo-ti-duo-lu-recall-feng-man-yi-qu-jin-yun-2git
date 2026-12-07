"""Heterogeneous tri-path queen recall (BM25 + climate cosine + transit proximity) & RRF fusion."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot, NormalizedBreederRequest
from queen_bee_recall.breeder_tri_hit.contracts import (
    OfflineRecallEvalSummary,
    PathScoreDiagnostic,
    RecalledQueenCandidate,
    TriPathRecallReport,
)


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def _build_inverted_bm25_scores(
    request: NormalizedBreederRequest,
    lots: Sequence[BreedingQueenLot],
    k1: float = 1.5,
    b: float = 0.75,
) -> dict[str, float]:
    if not lots:
        return {}
    inverted_index: dict[str, list[tuple[str, int]]] = defaultdict(list)
    doc_lengths: dict[str, int] = {}
    for lot in lots:
        doc_tokens = list(lot.trait_tokens) + [lot.subspecies, lot.mating_line]
        doc_lengths[lot.lot_id] = len(doc_tokens)
        tf_counts = Counter(doc_tokens)
        for token, freq in tf_counts.items():
            inverted_index[token].append((lot.lot_id, freq))

    num_docs = len(lots)
    avg_dl = sum(doc_lengths.values()) / max(1, num_docs)
    scores: dict[str, float] = {lot.lot_id: 0.0 for lot in lots}

    query_terms = list(request.trait_tokens) + [request.subspecies, request.mating_line]
    for term in dict.fromkeys(query_terms):
        postings = inverted_index.get(term, ())
        df = len(postings)
        if df == 0:
            continue
        idf = math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))
        for lot_id, tf in postings:
            dl = doc_lengths[lot_id]
            denom = tf + k1 * (1.0 - b + b * (dl / max(1e-9, avg_dl)))
            scores[lot_id] += idf * ((tf * (k1 + 1.0)) / max(1e-9, denom))
    return scores


def _rank_order(lot_ids: Sequence[str], score_map: Mapping[str, float]) -> dict[str, int]:
    ordered = sorted(lot_ids, key=lambda lid: (-score_map[lid], lid))
    return {lid: idx + 1 for idx, lid in enumerate(ordered)}


def _quantile_from_rank(rank: int, total: int) -> float:
    if total <= 1:
        return 1.0
    return 1.0 - (rank - 1) / (total - 1)


def fuse_tri_path_recall(
    request: NormalizedBreederRequest,
    catalog: Sequence[BreedingQueenLot],
    config: Mapping[str, object] | None = None,
    raw_score_multipliers: Mapping[str, float] | None = None,
) -> TriPathRecallReport:
    """Recall lots across 3 heterogeneous paths and fuse via scale-invariant RRF + quantile rank."""
    cfg = dict(config or {})
    rrf_k = int(cfg.get("rrf_k", 60))
    bm25_k1 = float(cfg.get("bm25_k1", 1.5))
    bm25_b = float(cfg.get("bm25_b", 0.75))
    weights_raw = cfg.get("path_weights")
    if isinstance(weights_raw, Mapping):
        w_trait = float(weights_raw.get("trait_bm25", 0.42))
        w_clim = float(weights_raw.get("climate_cosine", 0.33))
        w_trans = float(weights_raw.get("transit_proximity", 0.25))
    else:
        w_trait, w_clim, w_trans = 0.42, 0.33, 0.25

    weight_sum = max(1e-9, w_trait + w_clim + w_trans)
    w_trait /= weight_sum
    w_clim /= weight_sum
    w_trans /= weight_sum

    multipliers = dict(raw_score_multipliers or {})
    m_trait = float(multipliers.get("trait_bm25", 1.0))
    m_clim = float(multipliers.get("climate_cosine", 1.0))
    m_trans = float(multipliers.get("transit_proximity", 1.0))

    # Pre-filter by transit time cap & non-zero stock so impossible transit orders yield explicit empty pool
    eligible_lots = [
        lot
        for lot in catalog
        if lot.available_cages > 0 and lot.transit_base_hours <= request.max_transit_hours * 1.5
    ]
    filtered_out_count = len(catalog) - len(eligible_lots)

    if not eligible_lots:
        return TriPathRecallReport(
            request_id=request.request_id,
            status_code="EMPTY_RECALL_POOL",
            candidates=(),
            total_catalog_lots=len(catalog),
            filtered_out_count=filtered_out_count,
            metadata={"reason": "No lots satisfied cage stock and transit duration envelope"},
        )

    bm25_scores = _build_inverted_bm25_scores(request, eligible_lots, k1=bm25_k1, b=bm25_b)
    climate_scores: dict[str, float] = {}
    transit_scores: dict[str, float] = {}

    for lot in eligible_lots:
        bm25_scores[lot.lot_id] = bm25_scores[lot.lot_id] * m_trait
        cos_val = _cosine_similarity(request.target_climate_vector, lot.climate_vector)
        climate_scores[lot.lot_id] = cos_val * m_clim

        region_bonus = 0.20 if lot.yard_region == request.destination_region else 0.0
        subspecies_bonus = 0.15 if lot.subspecies == request.subspecies else 0.0
        mating_bonus = 0.10 if lot.mating_line == request.mating_line else 0.0
        transit_decay = math.exp(-lot.transit_base_hours / max(1.0, request.max_transit_hours))
        thermal_margin = max(0.0, (lot.max_safe_temp_c - request.forecast_ambient_c) / 20.0)
        raw_transit = transit_decay + 0.35 * min(1.0, thermal_margin) + region_bonus + subspecies_bonus + mating_bonus
        transit_scores[lot.lot_id] = raw_transit * m_trans

    lot_ids = [lot.lot_id for lot in eligible_lots]
    trait_ranks = _rank_order(lot_ids, bm25_scores)
    climate_ranks = _rank_order(lot_ids, climate_scores)
    transit_ranks = _rank_order(lot_ids, transit_scores)

    total_n = len(eligible_lots)
    fused_candidates: list[RecalledQueenCandidate] = []
    for lot in eligible_lots:
        lid = lot.lot_id
        r_t = trait_ranks[lid]
        r_c = climate_ranks[lid]
        r_p = transit_ranks[lid]
        rrf = (
            w_trait / (rrf_k + r_t)
            + w_clim / (rrf_k + r_c)
            + w_trans / (rrf_k + r_p)
        )
        q_fused = (
            w_trait * _quantile_from_rank(r_t, total_n)
            + w_clim * _quantile_from_rank(r_c, total_n)
            + w_trans * _quantile_from_rank(r_p, total_n)
        )
        # RRF primary + quantile tie-breaker; completely invariant to positive scaling of raw path scores
        combined = rrf + 1e-4 * q_fused
        diag = PathScoreDiagnostic(
            trait_bm25_raw=bm25_scores[lid],
            climate_cosine_raw=climate_scores[lid],
            transit_proximity_raw=transit_scores[lid],
            trait_rank=r_t,
            climate_rank=r_c,
            transit_rank=r_p,
            rrf_score=rrf,
            quantile_fused_score=q_fused,
        )
        fused_candidates.append(
            RecalledQueenCandidate(
                lot=lot,
                fused_score=combined,
                fusion_rank=0,
                diagnostics=diag,
            )
        )

    fused_candidates.sort(key=lambda item: (-item.fused_score, item.lot.lot_id))
    ranked = tuple(
        RecalledQueenCandidate(
            lot=item.lot,
            fused_score=item.fused_score,
            fusion_rank=idx + 1,
            diagnostics=item.diagnostics,
        )
        for idx, item in enumerate(fused_candidates)
    )
    return TriPathRecallReport(
        request_id=request.request_id,
        status_code="OK",
        candidates=ranked,
        total_catalog_lots=len(catalog),
        filtered_out_count=filtered_out_count,
        metadata={"rrf_k": rrf_k, "path_weights": {"trait": w_trait, "climate": w_clim, "transit": w_trans}},
    )


def evaluate_recall_ndcg_safe(
    query_results: Sequence[tuple[str, Sequence[str], Sequence[str]]],
    k: int = 5,
) -> OfflineRecallEvalSummary:
    """Compute Recall@K and NDCG@K safely without 0/0 or fake 1.0 on empty positives."""
    cutoff = max(1, int(k))
    evaluated = 0
    empty_positives = 0
    recall_sum = 0.0
    ndcg_sum = 0.0
    per_query: list[dict[str, Any]] = []

    for query_id, predicted_ids, relevant_ids in query_results:
        rel_set = {rid for rid in relevant_ids if rid}
        if not rel_set:
            empty_positives += 1
            per_query.append(
                {
                    "query_id": query_id,
                    "status_code": "NO_POSITIVE_GROUND_TRUTH",
                    "recall_at_k": None,
                    "ndcg_at_k": None,
                }
            )
            continue

        top_k = list(predicted_ids)[:cutoff]
        hits = sum(1 for lid in top_k if lid in rel_set)
        recall_val = hits / len(rel_set)
        dcg = sum(1.0 / math.log2(idx + 2) for idx, lid in enumerate(top_k) if lid in rel_set)
        ideal_hits = min(len(rel_set), cutoff)
        idcg = sum(1.0 / math.log2(idx + 2) for idx in range(ideal_hits))
        ndcg_val = (dcg / idcg) if idcg > 0.0 else 0.0

        evaluated += 1
        recall_sum += recall_val
        ndcg_sum += ndcg_val
        per_query.append(
            {
                "query_id": query_id,
                "status_code": "OK",
                "recall_at_k": round(recall_val, 6),
                "ndcg_at_k": round(ndcg_val, 6),
            }
        )

    mean_recall = (recall_sum / evaluated) if evaluated > 0 else 0.0
    mean_ndcg = (ndcg_sum / evaluated) if evaluated > 0 else 0.0
    return OfflineRecallEvalSummary(
        k=cutoff,
        total_queries=len(query_results),
        evaluated_queries=evaluated,
        empty_positive_queries=empty_positives,
        mean_recall_at_k=mean_recall,
        mean_ndcg_at_k=mean_ndcg,
        per_query_status=tuple(per_query),
    )
