"""Lexical parser and field boundary validator for honeybee breeder requests."""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_req_lex.contracts import (
    BreedingQueenLot,
    NormalizedBreederRequest,
    SUPPORTED_MATING_LINES,
    SUPPORTED_SUBSPECIES,
)
from queen_bee_recall.core import ApiaryValidationError, parse_utc_timestamp

_REGION_PATTERN = re.compile(r"^[A-Z]{2}-[A-Z]{2}-\d{2}$")
_TOKEN_SPLIT = re.compile(r"[^a-z0-9_]+")
_SUBSPECIES_ALIASES = {
    "apis mellifera carnica": "carniolan",
    "carnica": "carniolan",
    "carniolan": "carniolan",
    "apis mellifera ligustica": "italian",
    "ligustica": "italian",
    "italian": "italian",
    "apis mellifera caucasica": "caucasian",
    "caucasica": "caucasian",
    "caucasian": "caucasian",
    "buckfast": "buckfast",
    "anatolian": "anatolian",
}


def tokenize_trait_query(raw_text: str) -> tuple[str, ...]:
    if not isinstance(raw_text, str):
        raise ApiaryValidationError(
            "QBR_INVALID_QUERY_TEXT",
            "trait_query must be a string",
            {"value_type": type(raw_text).__name__},
        )
    normalized = unicodedata.normalize("NFKC", raw_text).lower().strip()
    if not normalized:
        raise ApiaryValidationError(
            "QBR_EMPTY_TRAIT_QUERY",
            "trait_query must not be blank",
            {},
        )
    tokens = [tok for tok in _TOKEN_SPLIT.split(normalized) if tok]
    if not tokens:
        raise ApiaryValidationError(
            "QBR_EMPTY_TRAIT_QUERY",
            "trait_query yielded zero valid lexical tokens",
            {"raw_text": raw_text},
        )
    return tuple(dict.fromkeys(tokens))


def validate_finite_float(value: Any, field_name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiaryValidationError(
            "QBR_INVALID_NUMERIC_FIELD",
            f"Field '{field_name}' must be a finite number",
            {"field": field_name, "value": value},
        )
    num = float(value)
    if not math.isfinite(num) or num < low or num > high:
        raise ApiaryValidationError(
            "QBR_NUMERIC_OUT_OF_RANGE",
            f"Field '{field_name}'={num} outside allowed bounds [{low}, {high}]",
            {"field": field_name, "value": num, "min": low, "max": high},
        )
    return num


def validate_climate_vector(raw_vec: Any, field_name: str = "target_climate_vector") -> tuple[float, float, float, float]:
    if not isinstance(raw_vec, Sequence) or isinstance(raw_vec, (str, bytes)) or len(raw_vec) != 4:
        raise ApiaryValidationError(
            "QBR_INVALID_CLIMATE_VECTOR",
            f"{field_name} must be a 4-element numeric vector",
            {"field": field_name, "value": raw_vec},
        )
    coords = tuple(validate_finite_float(elem, f"{field_name}[{idx}]", 0.0, 1.5) for idx, elem in enumerate(raw_vec))
    norm_sq = sum(c * c for c in coords)
    if norm_sq <= 1e-12:
        raise ApiaryValidationError(
            "QBR_ZERO_CLIMATE_VECTOR",
            f"{field_name} must have non-zero L2 norm",
            {"field": field_name},
        )
    return coords  # type: ignore[return-value]


def parse_breeder_request_payload(payload: Mapping[str, Any]) -> NormalizedBreederRequest:
    if not isinstance(payload, Mapping):
        raise ApiaryValidationError("QBR_MALFORMED_REQUEST", "Request payload must be a JSON object", {})

    required_fields = (
        "request_id",
        "destination_region",
        "subspecies",
        "mating_line",
        "trait_query",
        "target_climate_vector",
        "forecast_ambient_c",
        "target_queens",
        "max_transit_hours",
        "request_time_utc",
    )
    missing = [field for field in required_fields if field not in payload]
    if missing:
        raise ApiaryValidationError(
            "QBR_MISSING_REQUEST_FIELDS",
            f"Missing required breeder request fields: {', '.join(missing)}",
            {"missing_fields": missing},
        )

    request_id = str(payload["request_id"]).strip()
    if not request_id:
        raise ApiaryValidationError("QBR_INVALID_REQUEST_ID", "request_id cannot be empty", {})

    apiary_name = str(payload.get("apiary_name") or "Cooperative Apiary").strip()
    region = unicodedata.normalize("NFKC", str(payload["destination_region"])).strip().upper()
    if not _REGION_PATTERN.match(region):
        raise ApiaryValidationError(
            "QBR_INVALID_REGION_CODE",
            f"destination_region '{region}' must follow XX-XX-00 format",
            {"destination_region": region},
        )

    subspecies_raw = unicodedata.normalize("NFKC", str(payload["subspecies"])).strip().lower()
    subspecies = _SUBSPECIES_ALIASES.get(subspecies_raw, subspecies_raw)
    if subspecies not in SUPPORTED_SUBSPECIES:
        raise ApiaryValidationError(
            "QBR_UNSUPPORTED_SUBSPECIES",
            f"Unsupported honeybee subspecies '{subspecies_raw}'",
            {"subspecies": subspecies_raw, "supported": sorted(SUPPORTED_SUBSPECIES)},
        )

    mating_line = unicodedata.normalize("NFKC", str(payload["mating_line"])).strip().lower()
    if mating_line not in SUPPORTED_MATING_LINES:
        raise ApiaryValidationError(
            "QBR_UNSUPPORTED_MATING_LINE",
            f"Unsupported mating_line '{mating_line}'",
            {"mating_line": mating_line, "supported": sorted(SUPPORTED_MATING_LINES)},
        )

    raw_query = str(payload["trait_query"])
    trait_tokens = tokenize_trait_query(raw_query)
    climate_vec = validate_climate_vector(payload["target_climate_vector"])
    forecast_ambient_c = validate_finite_float(payload["forecast_ambient_c"], "forecast_ambient_c", -20.0, 55.0)
    max_transit_hours = validate_finite_float(payload["max_transit_hours"], "max_transit_hours", 1.0, 168.0)

    raw_qty = payload["target_queens"]
    if isinstance(raw_qty, bool) or not isinstance(raw_qty, int) or raw_qty <= 0 or raw_qty > 500:
        raise ApiaryValidationError(
            "QBR_INVALID_TARGET_QUEENS",
            "target_queens must be an integer in [1, 500]",
            {"target_queens": raw_qty},
        )

    utc_dt = parse_utc_timestamp(str(payload["request_time_utc"]))
    utc_str = utc_dt.isoformat().replace("+00:00", "Z")

    return NormalizedBreederRequest(
        request_id=request_id,
        apiary_name=apiary_name,
        destination_region=region,
        subspecies=subspecies,
        mating_line=mating_line,
        trait_tokens=trait_tokens,
        raw_query_text=raw_query.strip(),
        target_climate_vector=climate_vec,
        forecast_ambient_c=forecast_ambient_c,
        target_queens=raw_qty,
        max_transit_hours=max_transit_hours,
        request_time_utc=utc_str,
    )


def parse_breeding_lot_record(record: Mapping[str, Any]) -> BreedingQueenLot:
    if not isinstance(record, Mapping):
        raise ApiaryValidationError("QBR_INVALID_LOT_RECORD", "Breeding yard lot must be a JSON mapping", {})
    lot_id = str(record.get("lot_id", "")).strip()
    if not lot_id:
        raise ApiaryValidationError("QBR_INVALID_LOT_ID", "lot_id must be a non-empty string", {})
    yard_region = unicodedata.normalize("NFKC", str(record.get("yard_region", ""))).strip().upper()
    if not _REGION_PATTERN.match(yard_region):
        raise ApiaryValidationError(
            "QBR_INVALID_REGION_CODE",
            f"yard_region '{yard_region}' must follow XX-XX-00 format",
            {"lot_id": lot_id, "yard_region": yard_region},
        )
    subspecies = _SUBSPECIES_ALIASES.get(str(record.get("subspecies", "")).strip().lower(), "")
    if subspecies not in SUPPORTED_SUBSPECIES:
        raise ApiaryValidationError(
            "QBR_UNSUPPORTED_SUBSPECIES",
            f"Lot '{lot_id}' has unsupported subspecies",
            {"lot_id": lot_id, "subspecies": record.get("subspecies")},
        )
    mating_line = str(record.get("mating_line", "")).strip().lower()
    if mating_line not in SUPPORTED_MATING_LINES:
        raise ApiaryValidationError(
            "QBR_UNSUPPORTED_MATING_LINE",
            f"Lot '{lot_id}' has unsupported mating_line",
            {"lot_id": lot_id, "mating_line": mating_line},
        )
    tokens_raw = record.get("trait_tokens")
    if not isinstance(tokens_raw, Sequence) or isinstance(tokens_raw, (str, bytes)) or not tokens_raw:
        raise ApiaryValidationError("QBR_INVALID_LOT_TRAITS", f"Lot '{lot_id}' requires non-empty trait_tokens", {})
    trait_tokens = tuple(dict.fromkeys(str(t).strip().lower() for t in tokens_raw if str(t).strip()))
    climate_vector = validate_climate_vector(record.get("climate_vector"), f"lot[{lot_id}].climate_vector")

    return BreedingQueenLot(
        lot_id=lot_id,
        yard_name=str(record.get("yard_name") or lot_id).strip(),
        yard_region=yard_region,
        subspecies=subspecies,
        mating_line=mating_line,
        trait_tokens=trait_tokens,
        climate_vector=climate_vector,
        max_safe_temp_c=validate_finite_float(record.get("max_safe_temp_c"), "max_safe_temp_c", 10.0, 50.0),
        yard_ambient_c=validate_finite_float(record.get("yard_ambient_c"), "yard_ambient_c", -10.0, 50.0),
        queen_age_days=int(validate_finite_float(record.get("queen_age_days"), "queen_age_days", 1.0, 365.0)),
        available_cages=int(validate_finite_float(record.get("available_cages"), "available_cages", 0.0, 5000.0)),
        transit_base_hours=validate_finite_float(record.get("transit_base_hours"), "transit_base_hours", 1.0, 240.0),
        varroa_mite_load_pct=validate_finite_float(record.get("varroa_mite_load_pct"), "varroa_mite_load_pct", 0.0, 25.0),
        historical_propensity=validate_finite_float(record.get("historical_propensity"), "historical_propensity", 1e-6, 1.0),
        historical_acceptance_rate=validate_finite_float(
            record.get("historical_acceptance_rate"), "historical_acceptance_rate", 0.0, 1.0
        ),
        base_quality_prior=validate_finite_float(record.get("base_quality_prior"), "base_quality_prior", 0.0, 1.0),
    )
