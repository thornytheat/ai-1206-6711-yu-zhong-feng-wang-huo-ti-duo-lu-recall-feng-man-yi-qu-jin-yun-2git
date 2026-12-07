"""Inventory-capped Decimal Hamilton largest-remainder integer cage allocator."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Sequence

from queen_bee_recall.cage_quota_mix.contracts import CageAllocationItem, CageAllocationPlan
from queen_bee_recall.core import ApiaryValidationError
from queen_bee_recall.queen_debias_cal.contracts import CalibratedQueenCandidate

_HAMILTON_PREC = 50


def allocate_queen_cages_hamilton(
    request_id: str,
    candidates: Sequence[CalibratedQueenCandidate],
    target_queens: int,
) -> CageAllocationPlan:
    """Allocate exact integer cages via iterative water-filling + Hamilton largest remainder."""
    if isinstance(target_queens, bool) or not isinstance(target_queens, int) or target_queens <= 0:
        raise ApiaryValidationError(
            "QBR_INVALID_TARGET_QUEENS",
            "target_queens must be a positive integer",
            {"target_queens": target_queens},
        )

    if not candidates:
        return CageAllocationPlan(
            request_id=request_id,
            status_code="EMPTY_ALLOCATION_POOL",
            target_queens=target_queens,
            effective_target_queens=0,
            allocated_total_cages=0,
            total_available_cages=0,
            conservation_verified=True,
            allocations=(),
            metadata={"reason": "No calibrated queen candidates available for cage allocation"},
        )

    total_stock = sum(max(0, c.lot.available_cages) for c in candidates)
    effective_target = min(target_queens, total_stock)
    if effective_target <= 0:
        return CageAllocationPlan(
            request_id=request_id,
            status_code="ZERO_CAGE_STOCK",
            target_queens=target_queens,
            effective_target_queens=0,
            allocated_total_cages=0,
            total_available_cages=total_stock,
            conservation_verified=True,
            allocations=(),
            metadata={"reason": "All eligible lots have zero available cages"},
        )

    with localcontext() as ctx:
        ctx.prec = _HAMILTON_PREC
        weights: dict[str, Decimal] = {}
        stocks: dict[str, int] = {}
        for cand in candidates:
            w = cand.probability_decimal
            if w < Decimal("0"):
                raise ApiaryValidationError("QBR_NEGATIVE_PROBABILITY", "Candidate probability cannot be negative", {})
            weights[cand.lot.lot_id] = w
            stocks[cand.lot.lot_id] = max(0, cand.lot.available_cages)

        # Iterative stock-cap water-filling before Hamilton rounding so capped lots release surplus quota
        allocated: dict[str, int] = {cand.lot.lot_id: 0 for cand in candidates}
        remainders: dict[str, Decimal] = {cand.lot.lot_id: Decimal("0") for cand in candidates}
        uncapped = [cand.lot.lot_id for cand in candidates if stocks[cand.lot.lot_id] > 0]
        remaining_target = effective_target

        while remaining_target > 0 and uncapped:
            weight_sum = sum(weights[lid] for lid in uncapped)
            if weight_sum <= Decimal("0"):
                equal_w = Decimal("1") / Decimal(len(uncapped))
                eff_weights = {lid: equal_w for lid in uncapped}
            else:
                eff_weights = {lid: weights[lid] / weight_sum for lid in uncapped}

            newly_capped = False
            for lid in list(uncapped):
                exact_quota = Decimal(remaining_target) * eff_weights[lid]
                if exact_quota >= Decimal(stocks[lid]):
                    allocated[lid] = stocks[lid]
                    remainders[lid] = Decimal("0")
                    remaining_target -= stocks[lid]
                    uncapped.remove(lid)
                    newly_capped = True

            if not newly_capped:
                floors: dict[str, int] = {}
                for lid in uncapped:
                    exact_quota = Decimal(remaining_target) * eff_weights[lid]
                    fl = int(exact_quota.to_integral_value(rounding=ROUND_DOWN))
                    floors[lid] = fl
                    allocated[lid] = fl
                    remainders[lid] = exact_quota - Decimal(fl)

                shortfall = remaining_target - sum(floors.values())
                if shortfall > 0:
                    order = sorted(
                        uncapped,
                        key=lambda lid: (-remainders[lid], -weights[lid], lid),
                    )
                    for lid in order:
                        if shortfall == 0:
                            break
                        if allocated[lid] < stocks[lid]:
                            allocated[lid] += 1
                            shortfall -= 1
                remaining_target = 0

        items: list[CageAllocationItem] = []
        for cand in candidates:
            lid = cand.lot.lot_id
            items.append(
                CageAllocationItem(
                    lot_id=lid,
                    yard_name=cand.lot.yard_name,
                    yard_region=cand.lot.yard_region,
                    allocated_cages=allocated[lid],
                    available_cages=stocks[lid],
                    share_probability=str(cand.probability_decimal),
                    fractional_remainder=str(remainders[lid].quantize(Decimal("0.000001"))),
                    capped_by_stock=(allocated[lid] == stocks[lid] and stocks[lid] > 0),
                )
            )

    allocated_sum = sum(item.allocated_cages for item in items)
    conserved = allocated_sum == effective_target
    status = "OK" if allocated_sum == target_queens else "PARTIAL_STOCK_ALLOCATED"
    return CageAllocationPlan(
        request_id=request_id,
        status_code=status,
        target_queens=target_queens,
        effective_target_queens=effective_target,
        allocated_total_cages=allocated_sum,
        total_available_cages=total_stock,
        conservation_verified=conserved,
        allocations=tuple(items),
        metadata={"method": "iterative_stock_capped_hamilton_largest_remainder"},
    )
