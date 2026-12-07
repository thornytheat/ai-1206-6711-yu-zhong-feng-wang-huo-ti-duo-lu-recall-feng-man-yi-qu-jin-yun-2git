"""Data contracts for parsed honeybee breeder requests and yard queen lots."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SUPPORTED_SUBSPECIES: frozenset[str] = frozenset(
    {
        "carniolan",
        "italian",
        "caucasian",
        "buckfast",
        "anatolian",
    }
)

SUPPORTED_MATING_LINES: frozenset[str] = frozenset(
    {
        "instrumental_insemination",
        "island_isolated",
        "mountain_open",
        "controlled_drone_yard",
    }
)


@dataclass(frozen=True)
class NormalizedBreederRequest:
    """Validated and normalized honeybee queen breeder recall request."""

    request_id: str
    apiary_name: str
    destination_region: str
    subspecies: str
    mating_line: str
    trait_tokens: tuple[str, ...]
    raw_query_text: str
    target_climate_vector: tuple[float, float, float, float]
    forecast_ambient_c: float
    target_queens: int
    max_transit_hours: float
    request_time_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "apiary_name": self.apiary_name,
            "destination_region": self.destination_region,
            "subspecies": self.subspecies,
            "mating_line": self.mating_line,
            "trait_tokens": list(self.trait_tokens),
            "raw_query_text": self.raw_query_text,
            "target_climate_vector": list(self.target_climate_vector),
            "forecast_ambient_c": self.forecast_ambient_c,
            "target_queens": self.target_queens,
            "max_transit_hours": self.max_transit_hours,
            "request_time_utc": self.request_time_utc,
        }


@dataclass(frozen=True)
class BreedingQueenLot:
    """Validated breeding yard queen lot record eligible for multi-path recall."""

    lot_id: str
    yard_name: str
    yard_region: str
    subspecies: str
    mating_line: str
    trait_tokens: tuple[str, ...]
    climate_vector: tuple[float, float, float, float]
    max_safe_temp_c: float
    yard_ambient_c: float
    queen_age_days: int
    available_cages: int
    transit_base_hours: float
    varroa_mite_load_pct: float
    historical_propensity: float
    historical_acceptance_rate: float
    base_quality_prior: float
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "yard_name": self.yard_name,
            "yard_region": self.yard_region,
            "subspecies": self.subspecies,
            "mating_line": self.mating_line,
            "trait_tokens": list(self.trait_tokens),
            "climate_vector": list(self.climate_vector),
            "max_safe_temp_c": self.max_safe_temp_c,
            "yard_ambient_c": self.yard_ambient_c,
            "queen_age_days": self.queen_age_days,
            "available_cages": self.available_cages,
            "transit_base_hours": self.transit_base_hours,
            "varroa_mite_load_pct": self.varroa_mite_load_pct,
            "historical_propensity": self.historical_propensity,
            "historical_acceptance_rate": self.historical_acceptance_rate,
            "base_quality_prior": self.base_quality_prior,
        }
