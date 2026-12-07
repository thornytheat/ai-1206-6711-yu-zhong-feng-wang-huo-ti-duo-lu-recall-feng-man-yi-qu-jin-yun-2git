"""Data contracts for integer mailing-cage quota conservation across breeding yards."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CageAllocationItem:
    """Single breeding yard allocation entry with remainder diagnostic."""

    lot_id: str
    yard_name: str
    yard_region: str
    allocated_cages: int
    available_cages: int
    share_probability: str
    fractional_remainder: str
    capped_by_stock: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "yard_name": self.yard_name,
            "yard_region": self.yard_region,
            "allocated_cages": self.allocated_cages,
            "available_cages": self.available_cages,
            "share_probability": self.share_probability,
            "fractional_remainder": self.fractional_remainder,
            "capped_by_stock": self.capped_by_stock,
        }


@dataclass(frozen=True)
class CageAllocationPlan:
    """Full conserved integer allocation plan across eligible breeding yards."""

    request_id: str
    status_code: str
    target_queens: int
    effective_target_queens: int
    allocated_total_cages: int
    total_available_cages: int
    conservation_verified: bool
    allocations: tuple[CageAllocationItem, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status_code": self.status_code,
            "target_queens": self.target_queens,
            "effective_target_queens": self.effective_target_queens,
            "allocated_total_cages": self.allocated_total_cages,
            "total_available_cages": self.total_available_cages,
            "conservation_verified": self.conservation_verified,
            "allocations": [a.to_dict() for a in self.allocations],
            "metadata": dict(self.metadata),
        }
