"""정비사업 구역 적재 — 원본 파일 1개를 출처별 스냅샷으로 대상 DB 에 반영한다 (ADR-019).

사용법 (원본은 수동 다운로드 — docs/adr/019 의 갱신 절차):
  python -m batch.redevelopment.load_redevelopment --source seoul_oa22856 \\
      --file reports/redevelopment/raw_seoul/seq2.xlsx --base-date 2026-06-30 --target local --dry-run
  python -m batch.redevelopment.load_redevelopment --source molit_15160169 \\
      --file reports/redevelopment/raw_molit/molit_redevelopment.csv --base-date 2026-05-18 --target local --apply

흐름: 원본 파싱 → 출처 범위 시도만 → 단계·사업유형 별칭 해석(모르는 표기는 중단) → 시군구 이름 해석
→ 재건축(공동주택) 구역을 단지와 연결 → (--apply) 한 트랜잭션에서 구역 upsert·사라진 구역 삭제·
자동 연결 재생성(manual 유지) → 검토 목록 CSV.
같은 원본으로 local·railway 를 각각 실행한다(구역 id 는 DB 마다 다르다). railway 는 건별 허락 후에만.
"""

from __future__ import annotations

import argparse
import csv
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from batch.redevelopment.codes import (
    build_alias_index,
    build_sigungu_index,
    parse_scope,
    resolve_all,
    resolve_sigungu,
)
from batch.redevelopment.matching import (
    METHOD_MANUAL,
    ApartmentRef,
    MatchResult,
    build_index,
    match_zone,
)
from batch.redevelopment.sources import (
    ZoneRecord,
    dedupe_records,
    parse_molit_csv,
    parse_seoul_xlsx,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPORT_DIR = ROOT / "reports" / "redevelopment"

SOURCE_GROUP = "redevelopment_source"
STAGE_GROUP = "redevelopment_stage"
BUSINESS_TYPE_GROUP = "redevelopment_business_type"
SIDO_GROUP = "sido"
SIGUNGU_GROUP = "sigungu"

PARSERS = {
    "seoul_oa22856": parse_seoul_xlsx,
    "molit_15160169": parse_molit_csv,
}
# 단지와 연결하는 사업유형. 재개발·단독주택 재건축 구역은 기존 아파트 단지가 아니라 동네 구역이라
# 지번·이름이 단지와 우연히 겹쳐도 같은 대상이 아니다 — 구역 행만 적재한다.
MATCHABLE_BUSINESS_TYPES = frozenset({"rebuild_apartment"})

_ZONE_COLUMNS = (
    "source",
    "source_zone_key",
    "sigungu_code",
    "zone_name",
    "business_type_code",
    "business_type_raw",
    "stage_code",
    "stage_raw",
    "jibun_address",
    "road_address",
    "zone_designated_on",
    "committee_on",
    "association_approved_on",
    "building_review_on",
    "project_approved_on",
    "management_disposal_on",
    "relocation_started_on",
    "construction_started_on",
    "count_existing_households",
    "count_planned_households",
    "source_base_date",
)
_UPSERT_SQL = f"""
INSERT INTO redevelopment_zone ({", ".join(_ZONE_COLUMNS)})
VALUES ({", ".join(["%s"] * len(_ZONE_COLUMNS))})
ON CONFLICT (source, source_zone_key) DO UPDATE SET
    {", ".join(f"{c} = EXCLUDED.{c}" for c in _ZONE_COLUMNS[2:])},
    updated_at = NOW()
RETURNING id
"""


@dataclass
class ResolvedZone:
    record: ZoneRecord
    sigungu_code: str
    business_type_code: str
    stage_code: str
    match: MatchResult | None = None  # 연결 대상 사업유형만


@dataclass
class LoadPlan:
    zones: list[ResolvedZone] = field(default_factory=list)
    unresolved_sigungu: list[ZoneRecord] = field(default_factory=list)
    out_of_scope: int = 0
    duplicates: int = 0


def _code_rows(conn, group_id: str) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT code, name, extra FROM common_code WHERE group_id = %s ORDER BY sort_order",
            [group_id],
        )
        return [dict(zip(("code", "name", "extra"), row)) for row in cur.fetchall()]


def _load_apartments(conn, scope: list[str]) -> list[ApartmentRef]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT pnu, COALESCE(group_pnu, pnu), sigungu_code, plat_plc,
                   COALESCE(display_name, bld_nm)
            FROM apartments
            WHERE LEFT(sigungu_code, 2) = ANY(%s) AND pnu NOT LIKE 'TRADE_%%'
            """,
            [scope],
        )
        return [ApartmentRef(*row) for row in cur.fetchall()]


def plan_load(conn, source: str, records: list[ZoneRecord]) -> LoadPlan:
    """원본 행 → 적재 계획(코드 해석·단지 연결). DB 는 읽기만 한다."""
    sources = {row["code"]: row for row in _code_rows(conn, SOURCE_GROUP)}
    if source not in sources:
        raise SystemExit(
            f"common_code {SOURCE_GROUP} 에 '{source}' 없음 — create_tables() 실행 필요"
        )
    scope = parse_scope(sources[source]["extra"])
    sido_by_name = {row["extra"]: row["code"] for row in _code_rows(conn, SIDO_GROUP)}

    plan = LoadPlan()
    # 범위 밖 시도는 이 출처로 적재하지 않으므로 중복 검사도 범위 안에서만 한다.
    in_scope = [r for r in records if sido_by_name.get(r.sido_name) in scope]
    plan.out_of_scope = len(records) - len(in_scope)
    in_scope, plan.duplicates = dedupe_records(in_scope)

    stage_index = build_alias_index(_code_rows(conn, STAGE_GROUP))
    type_index = build_alias_index(_code_rows(conn, BUSINESS_TYPE_GROUP))
    resolve_all((r.stage_raw for r in in_scope), stage_index, "단계")
    resolve_all((r.business_type_raw for r in in_scope), type_index, "사업유형")

    sigungu_index = build_sigungu_index(_code_rows(conn, SIGUNGU_GROUP))
    apartment_index = build_index(_load_apartments(conn, scope))
    for record in in_scope:
        sigungu_code = resolve_sigungu(
            sido_by_name[record.sido_name], record.sigungu_name, sigungu_index
        )
        if sigungu_code is None:
            plan.unresolved_sigungu.append(record)
            continue
        zone = ResolvedZone(
            record,
            sigungu_code,
            type_index[record.business_type_raw],
            stage_index[record.stage_raw],
        )
        if zone.business_type_code in MATCHABLE_BUSINESS_TYPES:
            zone.match = match_zone(
                sigungu_code, record.jibun_address, record.zone_name, apartment_index
            )
        plan.zones.append(zone)
    return plan


def apply_plan(conn, source: str, base_date: date, plan: LoadPlan) -> dict[str, int]:
    """한 트랜잭션: 구역 upsert → 이번 원본에 없는 구역 삭제 → 자동 연결 재생성(manual 유지)."""
    with conn.cursor() as cur:
        zone_ids: list[tuple[int, ResolvedZone]] = []
        for zone in plan.zones:
            r = zone.record
            cur.execute(
                _UPSERT_SQL,
                [
                    source,
                    r.source_zone_key,
                    zone.sigungu_code,
                    r.zone_name,
                    zone.business_type_code,
                    r.business_type_raw,
                    zone.stage_code,
                    r.stage_raw,
                    r.jibun_address,
                    r.road_address,
                    r.zone_designated_on,
                    r.committee_on,
                    r.association_approved_on,
                    r.building_review_on,
                    r.project_approved_on,
                    r.management_disposal_on,
                    r.relocation_started_on,
                    r.construction_started_on,
                    r.count_existing_households,
                    r.count_planned_households,
                    base_date,
                ],
            )
            zone_ids.append((cur.fetchone()[0], zone))
        cur.execute(
            "DELETE FROM redevelopment_zone WHERE source = %s AND NOT (source_zone_key = ANY(%s))",
            [source, [z.record.source_zone_key for z in plan.zones]],
        )
        removed = cur.rowcount
        cur.execute(
            """
            DELETE FROM redevelopment_zone_apartment l USING redevelopment_zone z
            WHERE l.zone_id = z.id AND z.source = %s AND l.match_method <> %s
            """,
            [source, METHOD_MANUAL],
        )
        links = 0
        for zone_id, zone in zone_ids:
            if zone.match is None:
                continue
            for pnu in zone.match.pnus:
                cur.execute(
                    """
                    INSERT INTO redevelopment_zone_apartment (zone_id, pnu, match_method)
                    VALUES (%s, %s, %s) ON CONFLICT (zone_id, pnu) DO NOTHING
                    """,
                    [zone_id, pnu, zone.match.method],
                )
                links += cur.rowcount
    conn.commit()
    return {
        "zones_upserted": len(zone_ids),
        "zones_removed": removed,
        "links_inserted": links,
    }


def summarize(plan: LoadPlan) -> dict[str, int]:
    matched = [z for z in plan.zones if z.match is not None]
    methods = Counter(z.match.method for z in matched if z.match.method)
    reasons = Counter(z.match.review_reason for z in matched if z.match.review_reason)
    return {
        "zones": len(plan.zones),
        "duplicates_dropped": plan.duplicates,
        "out_of_scope": plan.out_of_scope,
        "unresolved_sigungu": len(plan.unresolved_sigungu),
        "matchable_zones": len(matched),
        **{f"linked_{m}": c for m, c in sorted(methods.items())},
        **{f"review_{r}": c for r, c in sorted(reasons.items())},
    }


def write_review(plan: LoadPlan, path: Path, apartment_names: dict[str, str]) -> int:
    """연결하지 못한 재건축 구역과 시군구 미해석 행 → CSV (사람이 manual 연결 근거로 쓴다)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for zone in plan.zones:
        if zone.match is None or zone.match.review_reason is None:
            continue
        r = zone.record
        rows.append(
            [
                r.source_zone_key,
                zone.sigungu_code,
                r.sigungu_name,
                r.zone_name,
                r.jibun_address or "",
                r.stage_raw,
                zone.match.review_reason,
                " / ".join(
                    f"{p}:{apartment_names.get(p, '')}" for p in zone.match.candidates
                ),
            ]
        )
    for r in plan.unresolved_sigungu:
        rows.append(
            [
                r.source_zone_key,
                "",
                r.sigungu_name,
                r.zone_name,
                r.jibun_address or "",
                r.stage_raw,
                "unresolved_sigungu",
                "",
            ]
        )
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "source_zone_key",
                "sigungu_code",
                "sigungu_name",
                "zone_name",
                "jibun_address",
                "stage_raw",
                "reason",
                "candidates",
            ]
        )
        writer.writerows(rows)
    return len(rows)


def _apartment_names(conn, pnus: set[str]) -> dict[str, str]:
    if not pnus:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pnu, COALESCE(display_name, bld_nm) FROM apartments WHERE pnu = ANY(%s)",
            [list(pnus)],
        )
        return dict(cur.fetchall())


def _db_url(target: str) -> str:
    url = os.getenv("DATABASE_URL" if target == "local" else "RAILWAY_DATABASE_URL")
    if not url:
        raise SystemExit(f"{target} DB URL 미설정 (.env 확인)")
    return url


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    p = argparse.ArgumentParser(description="정비사업 구역 적재 (ADR-019)")
    p.add_argument("--source", choices=sorted(PARSERS), required=True)
    p.add_argument("--file", type=Path, required=True, help="수동 다운로드한 원본 파일")
    p.add_argument(
        "--base-date",
        type=date.fromisoformat,
        required=True,
        help="원본 기준일 YYYY-MM-DD",
    )
    p.add_argument("--target", choices=["local", "railway"], required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run", action="store_true", help="계획·검토 목록만, 쓰기 없음"
    )
    mode.add_argument("--apply", action="store_true")
    p.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
    args = p.parse_args()

    import psycopg2

    from batch.logger import setup_logger

    logger = setup_logger(f"redevelopment_{args.source}_{args.target}")
    records = PARSERS[args.source](args.file)
    logger.info(f"원본 {args.file.name}: {len(records):,}행")
    conn = psycopg2.connect(_db_url(args.target))
    try:
        plan = plan_load(conn, args.source, records)
        logger.info(f"계획: {summarize(plan)}")
        candidates = {p for z in plan.zones if z.match for p in z.match.candidates}
        review_path = (
            args.report_dir
            / f"review_{args.source}_{args.target}_{args.base_date:%Y%m%d}.csv"
        )
        count = write_review(plan, review_path, _apartment_names(conn, candidates))
        logger.info(f"검토 목록 {count}건 → {review_path}")
        if args.dry_run:
            logger.info("dry-run — 쓰기 없음")
            return
        logger.info(f"적재: {apply_plan(conn, args.source, args.base_date, plan)}")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
