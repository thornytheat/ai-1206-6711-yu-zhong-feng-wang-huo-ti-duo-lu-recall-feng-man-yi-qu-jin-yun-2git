"""Public facade service for parsing honeybee breeder requests and lot catalogs."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from queen_bee_recall.apiary_req_lex.contracts import BreedingQueenLot, NormalizedBreederRequest
from queen_bee_recall.apiary_req_lex.lex_validator import (
    parse_breeder_request_payload,
    parse_breeding_lot_record,
    tokenize_trait_query,
)
from queen_bee_recall.core import ApiaryValidationError


class ApiaryReqLexService:
    """Validates and normalizes breeder queen recall payloads and breeding yard catalogs."""

    def parse_request(self, payload: Mapping[str, Any]) -> NormalizedBreederRequest:
        return parse_breeder_request_payload(payload)

    def parse_catalog(self, records: Sequence[Mapping[str, Any]]) -> list[BreedingQueenLot]:
        if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
            raise ApiaryValidationError(
                "QBR_INVALID_CATALOG",
                "Breeding yard catalog must be a list of queen lot objects",
                {},
            )
        seen_ids: set[str] = set()
        lots: list[BreedingQueenLot] = []
        for record in records:
            lot = parse_breeding_lot_record(record)
            if lot.lot_id in seen_ids:
                raise ApiaryValidationError(
                    "QBR_DUPLICATE_LOT_ID",
                    f"Duplicate breeding lot_id '{lot.lot_id}' in catalog",
                    {"lot_id": lot.lot_id},
                )
            seen_ids.add(lot.lot_id)
            lots.append(lot)
        return lots

    def tokenize(self, query_text: str) -> tuple[str, ...]:
        return tokenize_trait_query(query_text)
