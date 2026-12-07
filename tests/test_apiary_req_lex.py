"""Independent unit tests for honeybee queen breeder request parsing and validation."""

from __future__ import annotations

import unittest

from queen_bee_recall.apiary_req_lex import ApiaryReqLexService
from queen_bee_recall.core import ApiaryValidationError


def _valid_request() -> dict[str, object]:
    return {
        "request_id": "REQ-LEX-001",
        "apiary_name": "Changbai Breeding Coop",
        "destination_region": "cn-jl-04",
        "subspecies": "Apis mellifera carnica",
        "mating_line": "instrumental_insemination",
        "trait_query": "Carniolan VSH Hygienic varroa-resistant!!",
        "target_climate_vector": [0.45, 0.62, 0.85, 0.80],
        "forecast_ambient_c": 24.5,
        "target_queens": 10,
        "max_transit_hours": 48.0,
        "request_time_utc": "2026-05-12T16:30:00+08:00",
    }


class TestApiaryReqLex(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ApiaryReqLexService()

    def test_valid_request_normalizes_alias_region_tokens_and_utc(self) -> None:
        parsed = self.svc.parse_request(_valid_request())
        self.assertEqual(parsed.subspecies, "carniolan")
        self.assertEqual(parsed.destination_region, "CN-JL-04")
        self.assertEqual(parsed.request_time_utc, "2026-05-12T08:30:00Z")
        self.assertEqual(parsed.trait_tokens, ("carniolan", "vsh", "hygienic", "varroa", "resistant"))

    def test_missing_required_fields_rejected(self) -> None:
        payload = _valid_request()
        del payload["target_queens"]
        with self.assertRaises(ApiaryValidationError) as ctx:
            self.svc.parse_request(payload)
        self.assertEqual(ctx.exception.code, "QBR_MISSING_REQUEST_FIELDS")

    def test_unsupported_subspecies_rejected(self) -> None:
        payload = _valid_request()
        payload["subspecies"] = "africanized_hybrid"
        with self.assertRaises(ApiaryValidationError) as ctx:
            self.svc.parse_request(payload)
        self.assertEqual(ctx.exception.code, "QBR_UNSUPPORTED_SUBSPECIES")

    def test_invalid_region_format_rejected(self) -> None:
        payload = _valid_request()
        payload["destination_region"] = "JILIN-99"
        with self.assertRaises(ApiaryValidationError) as ctx:
            self.svc.parse_request(payload)
        self.assertEqual(ctx.exception.code, "QBR_INVALID_REGION_CODE")

    def test_zero_climate_vector_and_nan_temp_rejected(self) -> None:
        zero_vec_payload = _valid_request()
        zero_vec_payload["target_climate_vector"] = [0.0, 0.0, 0.0, 0.0]
        with self.assertRaises(ApiaryValidationError) as ctx:
            self.svc.parse_request(zero_vec_payload)
        self.assertEqual(ctx.exception.code, "QBR_ZERO_CLIMATE_VECTOR")

        nan_payload = _valid_request()
        nan_payload["forecast_ambient_c"] = float("nan")
        with self.assertRaises(ApiaryValidationError) as ctx_nan:
            self.svc.parse_request(nan_payload)
        self.assertEqual(ctx_nan.exception.code, "QBR_NUMERIC_OUT_OF_RANGE")

    def test_duplicate_lot_ids_in_catalog_rejected(self) -> None:
        lot = {
            "lot_id": "QB-DUP-1",
            "yard_name": "Yard A",
            "yard_region": "CN-JL-04",
            "subspecies": "carniolan",
            "mating_line": "instrumental_insemination",
            "trait_tokens": ["carniolan", "vsh"],
            "climate_vector": [0.4, 0.6, 0.8, 0.7],
            "max_safe_temp_c": 35.0,
            "yard_ambient_c": 22.0,
            "queen_age_days": 15,
            "available_cages": 10,
            "transit_base_hours": 24.0,
            "varroa_mite_load_pct": 0.4,
            "historical_propensity": 0.3,
            "historical_acceptance_rate": 0.9,
            "base_quality_prior": 0.9,
        }
        with self.assertRaises(ApiaryValidationError) as ctx:
            self.svc.parse_catalog([lot, dict(lot)])
        self.assertEqual(ctx.exception.code, "QBR_DUPLICATE_LOT_ID")


if __name__ == "__main__":
    unittest.main()
