"""budget_list — "이 예산으로 살 수 있는 역세권 단지" 저장용 목록 (수도권, 10곳).

PRD 2026-12-24 §5. 넛지 점수 순위가 아니라 **조건을 통과한 단지 목록**이라 로컬 DB 만 쓴다.

의미론 (변경 금지):
- 가격은 apt_band_trend 가 아니라 실거래에서 직접 집계한다. 그 테이블의 '59' 면적대는
  전용 50~70㎡ 라, 그대로 쓰면 "59㎡" 제목에 51㎡·69㎡ 가격이 섞인다(2026-12-24 확인).
- 번호는 추천 순위가 아니라 세대수 순이다. 카드에 그렇게 적는다.
- 후보가 LIST_SIZE 에 못 미치면 줄여서 내지 않고 예외로 중단한다.

정책값(예산 하한 비율·거리·세대수·거래 하한·시군구 상한)의 출처는 rotation.yaml 의
series.budget_list 다. CLI 기본값을 두지 않는다.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime

from scripts.insta_cards.copywriting import apply_overrides, build_budget_list_copy
from scripts.insta_cards.datasources import (
    ELIGIBLE_TRADE_DAYS,
    EXCLUDED_DEALING_GBN,
    DataSourceError,
    open_local_db,
    query_all,
    stale_trade_warning,
)
from scripts.insta_cards.publication import (
    SCHEMA_VERSION,
    Condition,
    Item,
    MapCta,
    Metric,
    Narrative,
    Publication,
    Series,
)
from scripts.insta_cards.theme import format_eok

LIST_SIZE = 10
SCOPE_LABEL = "수도권"
# 대상 시도 목록 — 가격흐름 화면과 같은 코드 그룹(서울·인천·경기).
SCOPE_CODE_GROUP = "rising_scope_sido"
MAP_NUDGE = "commute"  # 역세권 목록이므로 지도도 출퇴근 조건으로 연다


def _assert_exclusion_list_loaded(conn) -> None:
    """혼입 제외 목록이 비어 있으면 중단 — 비면 필터가 조용히 사라진다.

    sync_from_railway 직후 집계가 실패했을 때 생길 수 있다. 재생성은 CLAUDE.md 의
    '면적대 추세 집계' 명령.
    """
    rows = query_all(conn, "SELECT 1 FROM apt_band_trend_excluded_key LIMIT 1")
    if not rows:
        raise DataSourceError(
            "apt_band_trend_excluded_key 가 비어 있습니다 — 면적대 추세 집계를 먼저 실행하세요."
        )


def fetch_candidates(conn, args) -> list[dict]:
    """조건을 통과한 단지를 세대수 내림차순으로 반환 (동률은 pnu 순, 결정적)."""
    _assert_exclusion_list_loaded(conn)
    rows = query_all(
        conn,
        """
        SELECT a.pnu,
               COALESCE(a.display_name, a.bld_nm) AS name,
               a.sigungu_code,
               sido.name AS sido_name,
               sgg.extra AS sigungu_group,
               sgg.name AS sigungu_name,
               a.total_hhld_cnt AS household_count,
               LEFT(a.use_apr_day, 4) AS built_year,
               f.nearest_distance_m AS subway_distance_m,
               PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY t.deal_amount) AS median_amount,
               COUNT(*) AS trade_count
        FROM trade_history t
        JOIN trade_apt_mapping m ON m.apt_seq = t.apt_seq
        JOIN apartments a ON a.pnu = m.pnu
        JOIN common_code sido
          ON sido.group_id = %s AND sido.code = LEFT(a.sigungu_code, 2)
        JOIN common_code sgg
          ON sgg.group_id = 'sigungu' AND sgg.code = a.sigungu_code
        JOIN apt_facility_summary f
          ON f.pnu = a.pnu AND f.facility_subtype = 'subway'
        WHERE t.exclu_use_ar >= %s
          AND t.exclu_use_ar < %s
          AND t.deal_amount > 0
          AND t.dealing_gbn IS DISTINCT FROM %s
          AND make_date(t.deal_year, t.deal_month, t.deal_day)
              >= CURRENT_DATE - (%s || ' days')::interval
          AND a.total_hhld_cnt >= %s
          AND f.nearest_distance_m <= %s
          AND NOT EXISTS (
              SELECT 1 FROM apt_band_trend_excluded_key e WHERE e.apt_seq = t.apt_seq
          )
        GROUP BY a.pnu, sido.name, sgg.extra, sgg.name, f.nearest_distance_m
        HAVING COUNT(*) >= %s
           AND PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY t.deal_amount)
               BETWEEN %s AND %s
        ORDER BY a.total_hhld_cnt DESC, a.pnu
        """,
        [
            SCOPE_CODE_GROUP,
            args.min_area,
            args.max_area,
            EXCLUDED_DEALING_GBN,
            ELIGIBLE_TRADE_DAYS,
            args.min_hhld,
            args.max_subway_m,
            args.min_trades,
            args.budget * args.min_budget_ratio,
            args.budget,
        ],
    )
    return [dict(r) for r in rows]


def select_listings(candidates: list[dict], max_per_sigungu: int) -> list[dict]:
    """세대수 순서를 지키며 한 시군구가 목록을 차지하지 않게 고른다."""
    picked: list[dict] = []
    per_sigungu: Counter[str] = Counter()
    for candidate in candidates:
        code = candidate["sigungu_code"]
        if per_sigungu[code] >= max_per_sigungu:
            continue
        per_sigungu[code] += 1
        picked.append(candidate)
        if len(picked) == LIST_SIZE:
            return picked
    raise ValueError(
        f"조건을 통과한 단지 {len(picked)}곳 (시군구 상한 적용 전 {len(candidates)}곳) — "
        f"{LIST_SIZE}곳 미만이라 발행 중단. 예산이나 면적을 바꾸세요."
    )


def _region_label(row: dict) -> str:
    """'수원 영통구' · '서울 금천구' — 구 이름만으로는 어느 도시인지 알 수 없다."""
    return f"{row['sigungu_group'] or row['sido_name']} {row['sigungu_name']}"


def _to_item(rank: int, row: dict) -> Item:
    return Item(
        rank=rank,
        name=row["name"],
        region=_region_label(row),
        pnu=row["pnu"],
        metrics=(
            Metric("중위 실거래가", format_eok(round(row["median_amount"])), ""),
            Metric("지하철", f"{round(row['subway_distance_m']):,}", "m"),
            Metric("세대수", f"{row['household_count']:,}", "세대"),
            Metric(
                "준공",
                row["built_year"] or "정보 없음",
                "년" if row["built_year"] else "",
            ),
            Metric("거래", f"{row['trade_count']:,}", "건"),
        ),
        reasons=(),
    )


def _build_map_ctas(listings: list[dict], args) -> tuple[MapCta, ...]:
    """목록에 나온 시도마다 하나 (많이 나온 순). 지도는 수도권 전체를 한 번에 열 수 없다."""
    sido_counts = Counter(row["sido_name"] for row in listings)
    return tuple(
        MapCta(
            id=f"map-{i + 1}",
            label=f"{sido}에서 {format_eok(args.budget)} 이하 단지 지도로 찾기",
            nudges=(MAP_NUDGE,),
            sigungu_code=None,
            region_label=sido,
            keyword=sido,
            # min_smallest_area 가 없으면 소형 오피스텔이 지도 상위에 섞인다(2026-12-24 실측).
            filters={
                "min_area": args.min_area,
                "max_area": args.max_area,
                "min_smallest_area": args.min_smallest_area,
                "max_price": args.budget,
                "min_hhld": args.min_hhld,
            },
        )
        for i, (sido, _) in enumerate(sido_counts.most_common())
    )


def run(args, *, slug, status, published_at, copy_overrides) -> Publication:
    conn = open_local_db()
    try:
        warning = stale_trade_warning(conn)
        if warning:
            print(warning)
        candidates = fetch_candidates(conn, args)
    finally:
        conn.close()
    listings = select_listings(candidates, args.max_per_sigungu)

    budget_label = format_eok(args.budget)
    area_label = f"{args.min_area:g}㎡"
    copy = build_budget_list_copy(budget_label, area_label, LIST_SIZE)
    if copy_overrides:
        copy = apply_overrides(copy, copy_overrides)

    today = date.today().isoformat()
    ratio = f"{args.min_budget_ratio:.0%}"
    return Publication(
        schema_version=SCHEMA_VERSION,
        slug=slug,
        status=status,
        series=Series.BUDGET_LIST,
        title=f"{budget_label}으로 살 수 있는 역세권 {area_label} {LIST_SIZE}곳",
        eyebrow="예산별 아파트 목록",
        hook=copy.hook,
        summary=(
            f"{SCOPE_LABEL} 지하철 {args.max_subway_m}m 이내, "
            f"{args.min_hhld}세대 이상 단지만 모았습니다."
        ),
        generated_at=datetime.now().isoformat(timespec="seconds"),
        published_at=published_at,
        data_as_of=today,
        period_label=f"계약일 기준 최근 {ELIGIBLE_TRADE_DAYS}일 실거래",
        cover_image="01-cover.png",
        cover_alt=f"{budget_label} 예산 {SCOPE_LABEL} 역세권 {area_label} 아파트 목록 카드",
        conditions=(
            Condition("예산", f"중위가 {budget_label}의 {ratio}~100%"),
            Condition("면적", f"전용 {area_label}대"),
            Condition("지하철", f"직선거리 {args.max_subway_m}m 이내"),
            Condition("최소 세대수", f"{args.min_hhld}세대"),
            Condition("지역", SCOPE_LABEL),
            Condition("기준일", today),
        ),
        items=tuple(_to_item(i + 1, row) for i, row in enumerate(listings)),
        secondary_items=None,
        comparison=None,
        narrative=Narrative(why=copy.why, fit_for=copy.fit_for),
        methodology=(
            (
                f"최근 {ELIGIBLE_TRADE_DAYS}일 전용 {area_label}대 매매의 중위가 "
                f"({EXCLUDED_DEALING_GBN} 제외 · {args.min_trades}건 이상)"
            ),
            f"번호는 추천 순위가 아니라 세대수 많은 순 · 한 시군구 최대 {args.max_per_sigungu}곳",
        ),
        caveats=(
            "투자 자문이 아닙니다.",
            "층·향·상태에 따라 실제 가격은 다르고, 세금·중개보수는 별도입니다.",
            "신고 지연으로 최근 거래가 늦게 반영될 수 있습니다.",
            "지도는 단지 평균 가격으로 계산해 이 목록과 다를 수 있습니다.",
        ),
        map_ctas=_build_map_ctas(listings, args),
    )
