"""Public facade service for conserved queen mailing-cage allocation."""

from __future__ import annotations

from typing import Sequence

from queen_bee_recall.cage_quota_mix.cage_allocator import allocate_queen_cages_hamilton
from queen_bee_recall.cage_quota_mix.contracts import CageAllocationPlan
from queen_bee_recall.queen_debias_cal.contracts import CalibratedQueenCandidate


class CageQuotaMixService:
    """Allocates integer queen cages across eligible yards with exact conservation."""

    def allocate(
        self,
        request_id: str,
        candidates: Sequence[CalibratedQueenCandidate],
        target_queens: int,
    ) -> CageAllocationPlan:
        return allocate_queen_cages_hamilton(
            request_id=request_id,
            candidates=candidates,
            target_queens=target_queens,
        )

    def summarize_by_region(self, plan: CageAllocationPlan) -> dict[str, int]:
        region_totals: dict[str, int] = {}
        for item in plan.allocations:
            region_totals[item.yard_region] = region_totals.get(item.yard_region, 0) + item.allocated_cages
        return dict(sorted(region_totals.items()))

    def verify_conservation(self, plan: CageAllocationPlan) -> bool:
        total_alloc = sum(item.allocated_cages for item in plan.allocations)
        within_stock = all(0 <= item.allocated_cages <= item.available_cages for item in plan.allocations)
        return (
            within_stock
            and total_alloc == plan.allocated_total_cages
            and total_alloc == plan.effective_target_queens
            and plan.conservation_verified
        )
