#!/usr/bin/env python3
"""Build sample_data/cold_start_replenishment.json with self-consistent evidence hashes.

The cold-start verifier recomputes SHA-256 over each evidence bundle excluding its
``*_hash`` field. This builder uses the same canonical helper so the shipped sample
contains genuinely verifiable (and one deliberately tampered) evidence bundles.

Run from repository root:
    PYTHONPATH=src /opt/py311/bin/python scripts/build_cold_start_sample.py
"""

from __future__ import annotations

import json
from pathlib import Path

from queen_bee_recall.cold_start_trial.evidence import compute_evidence_hash

ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = ROOT / "sample_data" / "cold_start_replenishment.json"


def with_pedigree_hash(bundle: dict) -> dict:
    bundle["certificate_hash"] = compute_evidence_hash(bundle, "certificate_hash")
    return bundle


def with_report_hash(bundle: dict, *, tamper: bool = False) -> dict:
    digest = compute_evidence_hash(bundle, "report_hash")
    if tamper:
        # Deliberately inconsistent claimed fingerprint to exercise hash mismatch.
        digest = ("0" if digest[0] != "0" else "1") + digest[1:]
    bundle["report_hash"] = "sha256:" + digest
    return bundle


def lot(
    lot_id: str,
    yard_name: str,
    region: str,
    subspecies: str,
    mating_line: str,
    tokens: list[str],
    climate: list[float],
    *,
    max_safe_temp: float,
    ambient: float,
    age_days: int,
    cages: int,
    transit_hours: float,
    mite_load: float,
    yard_id: str | None = None,
    history_count: int = 0,
    pedigree: dict | None = None,
    mite_report: dict | None = None,
) -> dict:
    record = {
        "lot_id": lot_id,
        "yard_id": yard_id or f"YARD-{lot_id}",
        "yard_name": yard_name,
        "yard_region": region,
        "subspecies": subspecies,
        "mating_line": mating_line,
        "trait_tokens": tokens,
        "climate_vector": climate,
        "max_safe_temp_c": max_safe_temp,
        "yard_ambient_c": ambient,
        "queen_age_days": age_days,
        "available_cages": cages,
        "transit_base_hours": transit_hours,
        "varroa_mite_load_pct": mite_load,
        # Cold-start yards have no meaningful historical priors; the trial flow
        # deliberately ignores these fields and decides from verified evidence.
        "historical_propensity": 0.5,
        "historical_acceptance_rate": 0.0,
        "base_quality_prior": 0.5,
        "mailing_history_count": history_count,
    }
    if pedigree is not None:
        record["pedigree_evidence"] = pedigree
    if mite_report is not None:
        record["mite_recheck_evidence"] = mite_report
    return record


def chain(links: list[tuple[int, str, str | None, str, str]]) -> list[dict]:
    """Build a lineage chain from (generation, queen_id, dam_id, sire_ref, record_ref)."""
    return [
        {
            "generation": gen,
            "queen_id": queen,
            **({"dam_id": dam} if dam else {}),
            "sire_ref": sire,
            "record_ref": ref,
        }
        for gen, queen, dam, sire, ref in links
    ]


def build_order() -> dict:
    pedigree_jl = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-JL-01-202607",
            "issuer": "National Bee Breeding Gene Bank (CNBBG)",
            "issued_at_utc": "2026-07-02T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CBJ-F01", None, "DRONE-YARD-CBJ-01", "PED-REC-CBJ-F01"),
                    (2, "Q-CBJ-F02", "Q-CBJ-F01", "II-LAB-JL", "PED-REC-CBJ-F02"),
                    (3, "Q-CBJ-F03", "Q-CBJ-F02", "DRONE-YARD-CBJ-02", "PED-REC-CBJ-F03"),
                    (4, "Q-CBJ-F04", "Q-CBJ-F03", "II-LAB-JL", "PED-REC-CBJ-F04"),
                ]
            ),
        }
    )
    mite_jl = with_report_hash(
        {
            "report_id": "MR-CS-JL-01-20260710",
            "lab": "Jilin Apicultural Inspection Laboratory (CNAS accredited)",
            "method": "combined_mite_wash_vsh_hygienic_brood",
            "sampled_at_utc": "2026-07-09T08:00:00Z",
            "tested_at_utc": "2026-07-10T10:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.32,
            "vsh_score": 0.91,
            "hygienic_removal_pct": 95.0,
            "retest_round": 2,
        }
    )

    pedigree_he = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-HE-02-202606",
            "issuer": "Hebei Buckfast Breeding Association",
            "issued_at_utc": "2026-06-20T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CBH-F01", None, "ISLAND-DRONE-HE-01", "PED-REC-CBH-F01"),
                    (2, "Q-CBH-F02", "Q-CBH-F01", "ISLAND-DRONE-HE-01", "PED-REC-CBH-F02"),
                    (3, "Q-CBH-F03", "Q-CBH-F02", "CONTROLLED-DYARD-HE-02", "PED-REC-CBH-F03"),
                ]
            ),
        }
    )
    mite_he = with_report_hash(
        {
            "report_id": "MR-CS-HE-02-20260712",
            "lab": "Chengde Veterinary Apiculture Lab",
            "method": "mite_wash_plus_vsh_assay",
            "sampled_at_utc": "2026-07-11T09:30:00Z",
            "tested_at_utc": "2026-07-12T15:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.40,
            "vsh_score": 0.86,
            "hygienic_removal_pct": 92.0,
            "retest_round": 1,
        }
    )

    pedigree_zj = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-ZJ-03-202607",
            "issuer": "Zhejiang Royal Jelly Breeding Station",
            "issued_at_utc": "2026-07-05T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CZJ-F01", None, "ISLAND-DRONE-ZJ-09", "PED-REC-CZJ-F01"),
                    (2, "Q-CZJ-F02", "Q-CZJ-F01", "ISLAND-DRONE-ZJ-09", "PED-REC-CZJ-F02"),
                ]
            ),
        }
    )
    mite_zj = with_report_hash(
        {
            "report_id": "MR-CS-ZJ-03-20260715",
            "lab": "Tonglu Bee Product Quality Testing Center",
            "method": "hygienic_brood_removal_mite_wash",
            "sampled_at_utc": "2026-07-14T10:00:00Z",
            "tested_at_utc": "2026-07-15T11:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.62,
            "hygienic_removal_pct": 86.0,
            "retest_round": 1,
        }
    )

    # CS-XJ-04: two generation links but the dam link is broken.
    pedigree_xj_broken = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-XJ-04-202607",
            "issuer": "Ili Valley Apiculture Cooperative Registry",
            "issued_at_utc": "2026-07-01T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": [
                {"generation": 1, "queen_id": "Q-CXJ-F01", "sire_ref": "MOUNTAIN-DRONE-XJ-03", "record_ref": "PED-REC-CXJ-F01"},
                {"generation": 2, "queen_id": "Q-CXJ-F02", "dam_id": "Q-SOME-OTHER-QUEEN", "sire_ref": "MOUNTAIN-DRONE-XJ-03", "record_ref": "PED-REC-CXJ-F02"},
            ],
        }
    )
    mite_xj = with_report_hash(
        {
            "report_id": "MR-CS-XJ-04-20260713",
            "lab": "Xinjiang Animal Disease Control Lab",
            "method": "mite_wash",
            "tested_at_utc": "2026-07-13T12:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.48,
            "vsh_score": 0.72,
            "hygienic_removal_pct": 84.0,
        }
    )

    # CS-SC-05: pedigree fine, mite report fingerprint tampered.
    pedigree_sc = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-SC-05-202606",
            "issuer": "Sichuan Bee Breeding Farm Association",
            "issued_at_utc": "2026-06-25T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CSC-F01", None, "CONTROLLED-DYARD-SC-07", "PED-REC-CSC-F01"),
                    (2, "Q-CSC-F02", "Q-CSC-F01", "CONTROLLED-DYARD-SC-07", "PED-REC-CSC-F02"),
                    (3, "Q-CSC-F03", "Q-CSC-F02", "CONTROLLED-DYARD-SC-07", "PED-REC-CSC-F03"),
                ]
            ),
        }
    )
    mite_sc_tampered = with_report_hash(
        {
            "report_id": "MR-CS-SC-05-20260711",
            "lab": "Qionglai Veterinary Inspection Station",
            "method": "mite_wash_vsh_assay",
            "tested_at_utc": "2026-07-11T09:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.55,
            "vsh_score": 0.7,
            "hygienic_removal_pct": 82.0,
        },
        tamper=True,
    )

    # CS-YN-06: pedigree present but no mite re-inspection evidence at all.
    pedigree_yn = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-YN-06-202607",
            "issuer": "Honghe Plateau Queen Center Registry",
            "issued_at_utc": "2026-07-03T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CYN-F01", None, "CONTROLLED-DYARD-YN-12", "PED-REC-CYN-F01"),
                    (2, "Q-CYN-F02", "Q-CYN-F01", "CONTROLLED-DYARD-YN-12", "PED-REC-CYN-F02"),
                ]
            ),
        }
    )

    # CS-FJ-10: recheck report older than the 45-day freshness window.
    pedigree_fj = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-FJ-10-202605",
            "issuer": "Fujian Apiculture Technology Extension Station",
            "issued_at_utc": "2026-05-10T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CFJ-F01", None, "MOUNTAIN-DRONE-FJ-08", "PED-REC-CFJ-F01"),
                    (2, "Q-CFJ-F02", "Q-CFJ-F01", "MOUNTAIN-DRONE-FJ-08", "PED-REC-CFJ-F02"),
                ]
            ),
        }
    )
    mite_fj_stale = with_report_hash(
        {
            "report_id": "MR-CS-FJ-10-20260520",
            "lab": "Fuzhou Animal Health Inspection Lab",
            "method": "mite_wash_hygienic_brood",
            "tested_at_utc": "2026-05-20T10:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.5,
            "hygienic_removal_pct": 88.0,
        }
    )

    # CS-SD-11: fresh report but mite load above the strict trial cap and no marker.
    pedigree_sd = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-SD-11-202607",
            "issuer": "Shandong Bee Industry Association",
            "issued_at_utc": "2026-07-06T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CSD-F01", None, "CONTROLLED-DYARD-SD-02", "PED-REC-CSD-F01"),
                    (2, "Q-CSD-F02", "Q-CSD-F01", "CONTROLLED-DYARD-SD-02", "PED-REC-CSD-F02"),
                ]
            ),
        }
    )
    mite_sd_high = with_report_hash(
        {
            "report_id": "MR-CS-SD-11-20260716",
            "lab": "Jinan Veterinary Quarantine Lab",
            "method": "mite_wash",
            "tested_at_utc": "2026-07-16T08:30:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 1.6,
        }
    )

    # Embargo-zone yards with PERFECT evidence: they must still be excluded.
    pedigree_gd = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-GD-07-202607",
            "issuer": "Guangdong Bee Breeding Gene Bank",
            "issued_at_utc": "2026-07-01T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CGD-F01", None, "CONTROLLED-DYARD-GD-11", "PED-REC-CGD-F01"),
                    (2, "Q-CGD-F02", "Q-CGD-F01", "CONTROLLED-DYARD-GD-11", "PED-REC-CGD-F02"),
                    (3, "Q-CGD-F03", "Q-CGD-F02", "CONTROLLED-DYARD-GD-11", "PED-REC-CGD-F03"),
                ]
            ),
        }
    )
    mite_gd = with_report_hash(
        {
            "report_id": "MR-CS-GD-07-20260714",
            "lab": "Yuebei Quarantine Laboratory",
            "method": "combined_mite_wash_vsh_hygienic",
            "tested_at_utc": "2026-07-14T10:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.35,
            "vsh_score": 0.88,
            "hygienic_removal_pct": 91.0,
        }
    )

    pedigree_cq = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-CQ-08-202607",
            "issuer": "Chongqing Apiculture Research Institute",
            "issued_at_utc": "2026-07-02T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CCQ-F01", None, "MOUNTAIN-DRONE-CQ-08", "PED-REC-CCQ-F01"),
                    (2, "Q-CCQ-F02", "Q-CCQ-F01", "MOUNTAIN-DRONE-CQ-08", "PED-REC-CCQ-F02"),
                ]
            ),
        }
    )
    mite_cq = with_report_hash(
        {
            "report_id": "MR-CS-CQ-08-20260715",
            "lab": "Wushan Gorge Veterinary Lab",
            "method": "mite_wash_hygienic_brood",
            "tested_at_utc": "2026-07-15T09:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.5,
            "hygienic_removal_pct": 85.0,
        }
    )

    pedigree_hn = with_pedigree_hash(
        {
            "certificate_id": "PED-CS-HN-09-202607",
            "issuer": "Hunan Apiculture Breeding Station",
            "issued_at_utc": "2026-07-01T00:00:00Z",
            "verification_status": "verified",
            "lineage_chain": chain(
                [
                    (1, "Q-CHN-F01", None, "CONTROLLED-DYARD-HN-14", "PED-REC-CHN-F01"),
                    (2, "Q-CHN-F02", "Q-CHN-F01", "CONTROLLED-DYARD-HN-14", "PED-REC-CHN-F02"),
                    (3, "Q-CHN-F03", "Q-CHN-F02", "CONTROLLED-DYARD-HN-14", "PED-REC-CHN-F03"),
                ]
            ),
        }
    )
    mite_hn = with_report_hash(
        {
            "report_id": "MR-CS-HN-09-20260713",
            "lab": "Southern Hunan Quarantine Lab",
            "method": "mite_wash_vsh_assay",
            "tested_at_utc": "2026-07-13T14:00:00Z",
            "verification_status": "verified",
            "varroa_mite_load_pct": 0.42,
            "vsh_score": 0.79,
            "hygienic_removal_pct": 87.0,
        }
    )

    yards = [
        lot(
            "CS-JL-01", "Changbai Cold-Start Alpine Queen Yard", "CN-JL-06",
            "carniolan", "instrumental_insemination",
            ["carniolan", "vsh", "hygienic", "varroa", "winter", "alpine", "docile"],
            [0.42, 0.65, 0.88, 0.85],
            max_safe_temp=35.5, ambient=21.5, age_days=12, cages=16, transit_hours=26.0, mite_load=0.4,
            pedigree=pedigree_jl, mite_report=mite_jl,
        ),
        lot(
            "CS-HE-02", "Chengde Cold-Start Resistant Buckfast Yard", "CN-HE-05",
            "buckfast", "island_isolated",
            ["buckfast", "vsh", "hygienic", "varroa", "mite", "swarm", "docile"],
            [0.55, 0.58, 0.79, 0.60],
            max_safe_temp=36.0, ambient=24.0, age_days=19, cages=14, transit_hours=22.0, mite_load=0.3,
            pedigree=pedigree_he, mite_report=mite_he,
        ),
        lot(
            "CS-ZJ-03", "Tonglu Cold-Start Royal Jelly Yard", "CN-ZJ-09",
            "italian", "island_isolated",
            ["italian", "royal", "jelly", "hygienic", "brood", "comb", "docile"],
            [0.72, 0.82, 0.85, 0.22],
            max_safe_temp=37.0, ambient=27.5, age_days=16, cages=12, transit_hours=18.0, mite_load=0.7,
            pedigree=pedigree_zj, mite_report=mite_zj,
        ),
        lot(
            "CS-XJ-04", "Ili Cold-Start Caucasian Station", "CN-XJ-03",
            "caucasian", "mountain_open",
            ["caucasian", "alpine", "nectar", "winter", "docile", "propolis"],
            [0.48, 0.45, 0.84, 0.78],
            max_safe_temp=35.0, ambient=21.0, age_days=21, cages=10, transit_hours=38.0, mite_load=0.6,
            pedigree=pedigree_xj_broken, mite_report=mite_xj,
        ),
        lot(
            "CS-SC-05", "Qionglai Cold-Start Nectar Line Yard", "CN-SC-07",
            "italian", "controlled_drone_yard",
            ["italian", "nectar", "brood", "docile", "pollen"],
            [0.68, 0.78, 0.92, 0.35],
            max_safe_temp=36.5, ambient=26.5, age_days=14, cages=18, transit_hours=24.0, mite_load=0.9,
            pedigree=pedigree_sc, mite_report=mite_sc_tampered,
        ),
        lot(
            "CS-YN-06", "Honghe Cold-Start Plateau Queen Center", "CN-YN-12",
            "anatolian", "controlled_drone_yard",
            ["anatolian", "heat", "resilient", "forage", "hygienic", "nectar"],
            [0.78, 0.62, 0.81, 0.54],
            max_safe_temp=38.5, ambient=28.0, age_days=12, cages=14, transit_hours=32.0, mite_load=0.8,
            pedigree=pedigree_yn,
        ),
        lot(
            "CS-GD-07", "Yuebei Quarantine-Zone Cold Yard", "CN-GD-11",
            "italian", "mountain_open",
            ["italian", "heat", "resilient", "nectar", "brood", "varroa"],
            [0.89, 0.88, 0.74, 0.18],
            max_safe_temp=38.0, ambient=37.2, age_days=20, cages=20, transit_hours=26.0, mite_load=3.4,
            pedigree=pedigree_gd, mite_report=mite_gd,
        ),
        lot(
            "CS-CQ-08", "Wushan Gorge Heat-Zone Cold Yard", "CN-CQ-08",
            "carniolan", "controlled_drone_yard",
            ["carniolan", "nectar", "forage", "docile", "comb"],
            [0.85, 0.76, 0.79, 0.30],
            max_safe_temp=34.0, ambient=37.8, age_days=22, cages=11, transit_hours=30.0, mite_load=1.1,
            pedigree=pedigree_cq, mite_report=mite_cq,
        ),
        lot(
            "CS-HN-09", "Southern Hunan Quarantine-Zone Cold Yard", "CN-HN-14",
            "italian", "controlled_drone_yard",
            ["italian", "nectar", "hygienic", "varroa", "pollen"],
            [0.7, 0.72, 0.8, 0.4],
            max_safe_temp=36.5, ambient=30.0, age_days=18, cages=13, transit_hours=27.0, mite_load=0.9,
            pedigree=pedigree_hn, mite_report=mite_hn,
        ),
        lot(
            "CS-FJ-10", "Fuzhou Cold-Start Subtropical Yard", "CN-FJ-08",
            "italian", "island_isolated",
            ["italian", "nectar", "forage", "hygienic", "docile"],
            [0.74, 0.8, 0.82, 0.3],
            max_safe_temp=37.0, ambient=28.5, age_days=15, cages=9, transit_hours=20.0, mite_load=0.6,
            pedigree=pedigree_fj, mite_report=mite_fj_stale,
        ),
        lot(
            "CS-SD-11", "Jinan Cold-Start North China Yard", "CN-SD-02",
            "carniolan", "mountain_open",
            ["carniolan", "winter", "forage", "docile", "brood"],
            [0.5, 0.6, 0.8, 0.7],
            max_safe_temp=35.5, ambient=25.0, age_days=17, cages=10, transit_hours=30.0, mite_load=1.6,
            pedigree=pedigree_sd, mite_report=mite_sd_high,
        ),
    ]

    return {
        "order_id": "SUP-CS-20260718-001",
        "order_type": "cold_start_replenishment",
        "request_id": "REQ-SUP-CS-20260718-001",
        "apiary_name": "Songhua River Breeding Cooperative Supplement Intake",
        "destination_region": "CN-JL-04",
        "subspecies": "carniolan",
        "mating_line": "instrumental_insemination",
        "trait_query": "carniolan vsh hygienic varroa winter alpine docile",
        "target_climate_vector": [0.45, 0.62, 0.85, 0.80],
        "forecast_ambient_c": 34.0,
        "target_queens": 30,
        "max_transit_hours": 48.0,
        "request_time_utc": "2026-07-18T14:00:00Z",
        "operator": "breeding-recall-intake",
        "cold_start_yards": yards,
    }


def main() -> int:
    batch = {
        "batch_id": "CS-REPLENISH-BATCH-20260718",
        "batch_note": (
            "酷暑禁运挤走主供蜂场后的补单批次：候选池全部为无邮寄历史冷启动场；"
            "CS-GD-07/CS-CQ-08/CS-HN-09 位于禁运区，即使证据完整也必须排除。"
        ),
        "orders": [build_order()],
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(batch, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {OUT_PATH} with {len(batch['orders'][0]['cold_start_yards'])} cold-start yards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
