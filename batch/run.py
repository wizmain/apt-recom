"""배치 데이터 수집/갱신 CLI 진입점.

사용법:
  python batch/run.py --type trade
  python batch/run.py --type quarterly
  python batch/run.py --type annual
  python batch/run.py --type trade --dry-run
"""

import sys
import argparse
import time
from batch.logger import setup_logger, BatchResult
from batch.db import get_connection


def run_trade(args, logger, result):
    from batch.trade.collect_trades import collect_trades
    from batch.trade.load_trades import load_trades
    from batch.trade.recalc_price import recalc_price
    from batch.trade.enrich_apartments import enrich_new_apartments
    from batch.ml.build_undervalue import build_undervalue
    from batch.trade.trade_keys import try_trade_write_lock
    from batch.trade.trade_key_mapping import map_api_keys

    conn = get_connection()
    try:
        # 키 변경(batch.rekey_trades)과 동시에 거래 테이블을 쓰지 않는다 (ADR-015).
        # 조용히 진행하면 같은 행을 두 쪽이 바꾼다 — 실패로 기록하고 멈춘다.
        if not try_trade_write_lock(conn):
            logger.error("거래 쓰기 잠금 점유 중(키 변경 실행 중) — 이번 회차 중단")
            result.record("거래 쓰기 잠금", "critical", error="rekey_trades 실행 중")
            return

        # 1. 수집
        t0 = time.time()
        trade_rows, rent_rows, stats = collect_trades(
            conn, logger, dry_run=args.dry_run
        )
        # 예산 초과는 설계된 동작(부분 수집 보존)이라 실패로 올리지 않는다. 다만
        # 매 런 반복되면 수집이 예산 안에 못 들어온다는 뜻이라 요약에 남긴다.
        # 연결 불가 중단은 다르다 — 수집분은 보존하되 단계를 failed 로 올려 워크플로가
        # 실패로 끝나게 한다. 0건 적재가 success 로 묻히던 문제(2026-10-12).
        # 지난달 전부 0건(원천 이상 의심)도 같은 이유로 failed — 호출은 전부 '성공'인데
        # 수집 0건이 success 로 묻혔다(2026-11-28~30).
        notes = []
        if stats.aborted_unreachable:
            notes.append(
                f"API 연결 불가 — 연속 실패 {stats.consecutive_failures}콜, "
                f"{stats.districts_done}/{stats.districts_total} 지점 중단"
            )
        if stats.empty_past_months:
            notes.append(
                f"원천 이상 의심 — 지난달 정상 응답인데 0건 "
                f"({', '.join(stats.empty_past_months)})"
            )
        if stats.budget_exceeded:
            # 월별 진행을 함께 싣는다 — 지난달이 굶는지 요약만 보고 알 수 있게(2026-12-17)
            month_progress = ", ".join(
                f"{m} {n}/{stats.month_points_total}"
                for m, n in stats.month_points_done.items()
            )
            notes.append(
                f"예산 초과 {stats.districts_done}/{stats.districts_total} 지점 중단"
                + (f" (월별 {month_progress})" if month_progress else "")
            )
        if stats.failed:
            notes.append(f"실패 {stats.failed:,}콜({stats.failure_ratio:.1%})")
        result.record(
            "거래 데이터 수집",
            "failed"
            if stats.aborted_unreachable or stats.empty_past_months
            else "success",
            rows=len(trade_rows) + len(rent_rows),
            duration=time.time() - t0,
            error=" · ".join(notes),
        )

        if args.dry_run:
            logger.info("Dry-run 모드: DB 적재 생략")
            return

        # 2. 적재
        t0 = time.time()
        inserted = load_trades(conn, trade_rows, rent_rows, logger)
        result.record(
            "거래 데이터 적재", "success", rows=inserted, duration=time.time() - t0
        )

        # 2.5. 고유번호 키 매핑 — recalc_price 의 이름 매핑보다 먼저 (ADR-015)
        t0 = time.time()
        mapped = map_api_keys(conn, logger)
        conn.commit()
        result.record(
            "고유번호 키 매핑", "success", rows=mapped, duration=time.time() - t0
        )

        # 3. 가격 점수 재계산
        t0 = time.time()
        updated = recalc_price(conn, logger)
        result.record(
            "가격 점수 재계산", "success", rows=updated, duration=time.time() - t0
        )

        # 3.5. 저평가 점수 재계산 (hedonic 잔차) — 가격 라벨이 갱신된 직후가 정합적
        t0 = time.time()
        undervalued = build_undervalue(conn, logger)
        result.record(
            "저평가 점수 재계산", "success", rows=undervalued, duration=time.time() - t0
        )

        # 4. 신규 아파트 등록 + 건물정보 보충
        t0 = time.time()
        enriched, new_pnus = enrich_new_apartments(conn, logger)
        result.record(
            "신규 아파트 보충", "success", rows=enriched, duration=time.time() - t0
        )

        # 4.2. 신규 매핑 정합성 감사 — 판정만 하고 고치지 않는다.
        # 이름 매칭으로 만든 매핑은 apartments.bld_nm 이 K-APT 적재로 바뀌면
        # 조용히 어긋난다. 2026-08 에 5,460건이 쌓인 뒤에야 발견해 대량 교정했다.
        # 이번 배치가 만든 것만 검사해 같은 일이 다시 쌓이지 않게 한다.
        # 자동 교정은 하지 않는다 — 판정에 오탐이 있어 배치가 무단으로 매핑을
        # 바꾸면 정상 거래가 엉뚱한 곳으로 갈 수 있다. 교정은 사람이
        # scripts/rematch_bad_mappings.py 로 검토해 수행한다.
        if new_pnus:
            try:
                from batch.trade.audit_mappings import audit

                t0 = time.time()
                violations = audit(conn, logger, pnus=new_pnus)
                result.record(
                    "신규 매핑 감사",
                    "warning" if violations else "success",
                    rows=len(violations),
                    duration=time.time() - t0,
                )
            except Exception as e:
                logger.warning(f"신규 매핑 감사 실패: {e}")
                result.record("신규 매핑 감사", "warning", error=str(e))

        # 4.3. 지역코드 감사 — 미등록 시군구 코드 유입 감지 (ADR-013 Phase 3).
        # 2026-08 개편(광주·전남 → 12xxx)은 SGG_MISMATCH 808건이 쌓인 뒤에야
        # 발견됐다. DISTINCT 두 번이라 비용이 무시할 수준이어서 매 배치 돈다.
        try:
            from batch.region_codes import audit_unknown_codes

            t0 = time.time()
            unknown = audit_unknown_codes(conn, logger)
            result.record(
                "지역코드 감사",
                "warning" if unknown else "success",
                rows=len(unknown),
                duration=time.time() - t0,
            )
        except Exception as e:
            logger.warning(f"지역코드 감사 실패: {e}")
            result.record("지역코드 감사", "warning", error=str(e))

        # 4.5. 대시보드 집계 갱신 — 별도 커넥션에서 수행하여 선행 단계와 격리.
        #      선행 단계(load_trades/recalc_price/enrich)가 내부 commit 하지만 안전망으로 commit 재호출.
        #      집계 갱신 실패는 배치 전체 critical 오탐을 피하기 위해 warning record로 분리.
        conn.commit()
        try:
            from batch.trade.refresh_dashboard import refresh_dashboard_stats

            t0 = time.time()
            counts = refresh_dashboard_stats(logger)
            result.record(
                "대시보드 집계 갱신",
                "success",
                rows=sum(counts.values()),
                duration=time.time() - t0,
            )
        except Exception as e:
            logger.error(f"대시보드 집계 갱신 실패: {e}")
            result.record("대시보드 집계 갱신", "warning", error=str(e))

        # 4.6. 오르는 단지 면적대 추세 집계 — 대시보드 집계와 같은 격리(별도 커넥션,
        #      실패는 warning). 선행 단계는 4.5 에서 이미 commit 됐다.
        try:
            from batch.trade.refresh_band_trend import (
                EXCLUSION_RATIO_WARN,
                refresh_band_trend,
            )

            t0 = time.time()
            counts = refresh_band_trend(logger)
            # 면적대별 혼입 제외 비율 최댓값을 결과 요약에 남기고, 경고선을 넘으면
            # 판정 규칙 오작동(대량 오탐) 의심으로 warning 처리한다 (스펙 §5.3).
            max_ratio_pct = counts["max_excluded_ratio_pct"]
            over_warn = max_ratio_pct > EXCLUSION_RATIO_WARN * 100
            note = f"면적대별 혼입 제외 비율 최대 {max_ratio_pct}%"
            if over_warn:
                note += (
                    f" — 경고선 {EXCLUSION_RATIO_WARN:.0%} 초과, 판정 규칙 점검 필요"
                )
            result.record(
                "면적대 추세 집계",
                "warning" if over_warn else "success",
                rows=counts["monthly_rows"]
                + counts["trend_rows"]
                + counts["region_rows"],
                duration=time.time() - t0,
                error=note,
            )
        except Exception as e:
            logger.error(f"면적대 추세 집계 실패: {e}")
            result.record("면적대 추세 집계", "warning", error=str(e))

        # 5. K-APT 보완은 enrich_new_apartments 내부 Phase 3에서 처리됨

        # 6. 시설 집계 + 안전점수 + 유사도 벡터 (모든 데이터 반영 후 계산)
        if new_pnus:
            from batch.quarterly.recalc_summary import recalc_for_new_apartments

            t0 = time.time()
            recalc_for_new_apartments(conn, logger, new_pnus)
            result.record(
                "시설집계/안전점수",
                "success",
                rows=len(new_pnus),
                duration=time.time() - t0,
            )

            # 6b. 신규 아파트의 파생/외부 데이터 축 즉시 등록 (2026-07-05 감사).
            # 방치 시 배정초교는 다음 quarterly(최대 3개월), 건축물대장(승강기/주차)은
            # 무기한 중립 50 상태로 남는다. 배정초교는 위 시설 집계의 school 최근접
            # 거리를 프록시로 쓰므로 반드시 6단계 이후 실행. 실패는 거래 배치 본연
            # 기능을 해치지 않도록 warning 으로 격리.
            try:
                from batch.quarterly.assigned_school import recalc_assigned_school

                t0 = time.time()
                stats = recalc_assigned_school(conn, logger, pnu_list=new_pnus)
                result.record(
                    "신규 배정초교 등록",
                    "success",
                    rows=stats["total"],
                    duration=time.time() - t0,
                )
            except Exception as e:
                logger.warning(f"신규 배정초교 등록 실패: {e}")
                result.record("신규 배정초교 등록", "warning", error=str(e))

            try:
                from batch.annual.collect_building_register import (
                    collect_building_register,
                )

                t0 = time.time()
                stats = collect_building_register(conn, logger, pnu_list=new_pnus)
                result.record(
                    "신규 건축물대장 수집",
                    "success",
                    rows=stats["upserted"],
                    duration=time.time() - t0,
                )
            except Exception as e:
                logger.warning(f"신규 건축물대장 수집 실패: {e}")
                result.record("신규 건축물대장 수집", "warning", error=str(e))

        if enriched > 0:
            from batch.ml.build_vectors import build_all_vectors

            t0 = time.time()
            build_all_vectors(conn, logger)
            result.record("벡터 재생성", "success", duration=time.time() - t0)

    except Exception as e:
        logger.error(f"거래 배치 실패: {e}")
        result.record("거래 배치", "critical", error=str(e))
    finally:
        conn.close()


def run_quarterly(args, logger, result):
    from batch.quarterly.collect_facilities import collect_all_facilities
    from batch.quarterly.update_facilities import update_facilities
    from batch.quarterly.recalc_summary import recalc_summary

    conn = get_connection()
    try:
        # 1. 수집
        t0 = time.time()
        region = getattr(args, "region", "metro")
        facility_rows = collect_all_facilities(
            logger, dry_run=args.dry_run, region=region
        )
        result.record(
            "시설 데이터 수집",
            "success",
            rows=len(facility_rows),
            duration=time.time() - t0,
        )

        if args.dry_run:
            logger.info("Dry-run 모드: DB 갱신 생략")
            return

        # 2. DB 갱신
        t0 = time.time()
        upserted = update_facilities(conn, facility_rows, logger, region=region)
        result.record(
            "시설 DB 갱신", "success", rows=upserted, duration=time.time() - t0
        )

        # 3. 집계 재계산
        t0 = time.time()
        recalc_summary(conn, logger)
        result.record("시설 집계 재계산", "success", duration=time.time() - t0)

        # 4. 배정초교 거리 재계산 (education 넛지 1급 지표 — recalc_summary 의
        #    school 최근접 거리를 fallback 프록시로 쓰므로 반드시 3단계 이후 실행)
        from batch.quarterly.assigned_school import recalc_assigned_school

        t0 = time.time()
        stats = recalc_assigned_school(conn, logger)
        result.record(
            "배정초교 거리 재계산",
            "success",
            rows=stats["total"],
            duration=time.time() - t0,
        )

        # 5. 상가 시설(카페/키즈카페/펫샵/피트니스) 수집 + 부분 집계 (라이프점수
        #    Phase 2-2). recalc_summary(3단계)는 TRUNCATE 후 전체 subtype을
        #    재계산하므로 quarterly 정기 실행 시엔 상가 subtype도 자동
        #    포함되지만, 상가 수집이 그보다 늦게(5단계) 실행되므로 이번 회차에
        #    즉시 반영하려면 부분 집계(5b)가 필요하다. 실패해도 quarterly 본연
        #    기능(시설/배정초교)을 해치지 않도록 warning으로 격리.
        try:
            from batch.quarterly.collect_store_facilities import (
                STORE_SUBTYPE_CODES,
                collect_store_facilities,
            )
            from batch.quarterly.recalc_summary import recalc_summary_for_subtypes

            t0 = time.time()
            store_stats = collect_store_facilities(conn, logger)
            result.record(
                "상가 시설 수집",
                "success",
                rows=store_stats["upserted"],
                duration=time.time() - t0,
            )

            # 참고: 3단계 전체 recalc 가 (직전 회차) 상가 subtype 도 이미 집계하므로
            # 여기서 이중 계산되지만(회차당 수 초), 5단계 수집 실패 시에도 3단계
            # 산출물이 남는 resilience 를 위해 의도적으로 유지한다.
            t0 = time.time()
            store_subtypes = list(STORE_SUBTYPE_CODES.keys())
            upserted = recalc_summary_for_subtypes(conn, logger, store_subtypes)
            result.record(
                "상가 subtype 부분 집계",
                "success",
                rows=upserted,
                duration=time.time() - t0,
            )
        except Exception as e:
            logger.warning(f"상가 시설 수집/부분 집계 실패: {e}")
            result.record("상가 시설 수집/부분 집계", "warning", error=str(e))

        # 6. 심평원 병원 세분화(소아과/산부인과/종합병원) 수집 + 부분 집계 (라이프점수
        #    Phase 2-3). 5단계 상가와 동일한 이유로 부분 집계(6b)가 필요 —
        #    recalc_summary(3단계)가 전체 subtype을 재계산하지만 이번 회차
        #    수집분을 즉시 반영하려면 별도 호출이 필요하다. 실패해도 quarterly
        #    본연 기능(시설/배정초교)을 해치지 않도록 warning으로 격리.
        try:
            from batch.quarterly.collect_hira_hospitals import (
                HIRA_SUBTYPE_FILTERS,
                collect_hira_hospitals,
            )
            from batch.quarterly.recalc_summary import recalc_summary_for_subtypes

            t0 = time.time()
            hira_stats = collect_hira_hospitals(conn, logger)
            result.record(
                "심평원 병원 세분화 수집",
                "success",
                rows=hira_stats["upserted"],
                duration=time.time() - t0,
            )

            # 참고: 3단계 전체 recalc 가 (직전 회차) 병원 subtype 도 이미 집계하므로
            # 여기서 이중 계산되지만(회차당 수 초), 6단계 수집 실패 시에도 3단계
            # 산출물이 남는 resilience 를 위해 의도적으로 유지한다(5b와 동일 이유).
            t0 = time.time()
            hira_subtypes = list(HIRA_SUBTYPE_FILTERS.keys())
            upserted = recalc_summary_for_subtypes(conn, logger, hira_subtypes)
            result.record(
                "병원 subtype 부분 집계",
                "success",
                rows=upserted,
                duration=time.time() - t0,
            )
        except Exception as e:
            logger.warning(f"심평원 병원 수집/부분 집계 실패: {e}")
            result.record("심평원 병원 수집/부분 집계", "warning", error=str(e))

        # 7. 에어코리아 대기질(PM2.5) 수집 + apt_air_score 재계산 (라이프점수
        #    Phase 2-4). 측정소/월평균 수집부터 score_air 산출까지 단일 함수로
        #    캡슐화되어 있어 5/6단계와 달리 별도 부분 집계 호출이 불필요하다.
        #    실패해도 quarterly 본연 기능(시설/배정초교)을 해치지 않도록
        #    warning 으로 격리.
        try:
            from batch.quarterly.collect_air_quality import collect_air_quality

            t0 = time.time()
            air_stats = collect_air_quality(conn, logger)
            result.record(
                "에어코리아 대기질 수집 + apt_air_score",
                "success",
                rows=air_stats["scored"],
                duration=time.time() - t0,
            )
        except Exception as e:
            logger.warning(f"대기질 수집/점수 재계산 실패: {e}")
            result.record("대기질 수집/점수 재계산", "warning", error=str(e))

        # 8. NEIS 학원(입시.검정 및 보습) 수집 + 부분 집계 (라이프점수 Phase 2-5).
        #    5/6단계(상가/병원)와 동일한 이유로 부분 집계(8b)가 필요 —
        #    recalc_summary(3단계)가 전체 subtype을 재계산하지만 이번 회차
        #    수집분을 즉시 반영하려면 별도 호출이 필요하다. 실패해도 quarterly
        #    본연 기능(시설/배정초교)을 해치지 않도록 warning으로 격리.
        try:
            from batch.quarterly.collect_academies import collect_academies
            from batch.quarterly.recalc_summary import recalc_summary_for_subtypes

            t0 = time.time()
            academy_stats = collect_academies(conn, logger)
            result.record(
                "NEIS 학원 수집",
                "success",
                rows=academy_stats["upserted"],
                duration=time.time() - t0,
            )

            # 참고: 3단계 전체 recalc 가 (직전 회차) academy subtype 도 이미 집계하므로
            # 여기서 이중 계산되지만(회차당 수 초), 8단계 수집 실패 시에도 3단계
            # 산출물이 남는 resilience 를 위해 의도적으로 유지한다(5b/6b와 동일 이유).
            t0 = time.time()
            upserted = recalc_summary_for_subtypes(conn, logger, ["academy"])
            result.record(
                "학원 subtype 부분 집계",
                "success",
                rows=upserted,
                duration=time.time() - t0,
            )
        except Exception as e:
            logger.warning(f"NEIS 학원 수집/부분 집계 실패: {e}")
            result.record("NEIS 학원 수집/부분 집계", "warning", error=str(e))

    except Exception as e:
        logger.error(f"Quarterly 배치 실패: {e}")
        result.record("Quarterly 배치", "critical", error=str(e))
    finally:
        conn.close()


def run_annual(args, logger, result):
    from batch.annual.collect_stats import collect_population
    from batch.annual.update_stats import update_population

    conn = get_connection()
    try:
        # 1. 인구 수집 + 갱신
        t0 = time.time()
        pop_rows = collect_population(logger, dry_run=args.dry_run)
        result.record(
            "인구 데이터 수집", "success", rows=len(pop_rows), duration=time.time() - t0
        )

        if not args.dry_run and pop_rows:
            t0 = time.time()
            updated = update_population(conn, pop_rows, logger)
            result.record(
                "인구 DB 갱신", "success", rows=updated, duration=time.time() - t0
            )

        # 범죄 갱신은 batch/safety/load_safety_data.py (KOSIS 경찰청 통계 →
        # sigungu_crime_detail, 전국 268 시군구 백분위) 경로로 일원화됨.
        # 구 경로(collect_crime → sigungu_crime_score 77행)는 커버리지가 좁고
        # 스코어링에서 더 이상 참조하지 않아 제거 (2026-07-04, 라이프점수 Phase 0 후속).

    except Exception as e:
        logger.error(f"Annual 배치 실패: {e}")
        result.record("Annual 배치", "critical", error=str(e))
    finally:
        conn.close()


def run_mgmt_cost(args, logger, result):
    from batch.kapt.collect_mgmt_cost import collect_from_api

    conn = get_connection()
    try:
        t0 = time.time()
        count = collect_from_api(conn=conn, logger=logger, dry_run=args.dry_run)
        result.record(
            "관리비 API 수집", "success", rows=count, duration=time.time() - t0
        )
    except Exception as e:
        logger.error(f"관리비 배치 실패: {e}")
        result.record("관리비 배치", "critical", error=str(e))
    finally:
        conn.close()


def run_kapt_refresh(args, logger, result):
    from batch.kapt.collect_kapt_info import phase2_refresh

    conn = get_connection()
    try:
        t0 = time.time()
        count = phase2_refresh(conn, logger)
        result.record(
            "K-APT 정보 갱신", "success", rows=count, duration=time.time() - t0
        )
    except Exception as e:
        logger.error(f"K-APT 갱신 실패: {e}")
        result.record("K-APT 갱신", "critical", error=str(e))
    finally:
        conn.close()


def run_backfill(args, logger, result):
    from batch.trade.backfill_trades import backfill_trades
    from batch.trade.trade_keys import try_trade_write_lock

    conn = get_connection()
    try:
        # 키 변경(batch.rekey_trades)과 동시에 거래 테이블을 쓰지 않는다 (ADR-015, run_trade 와 동일).
        if not try_trade_write_lock(conn):
            logger.error("거래 쓰기 잠금 점유 중(키 변경 실행 중) — 백필 중단")
            result.record("거래 쓰기 잠금", "critical", error="rekey_trades 실행 중")
            return
        t0 = time.time()
        max_calls = args.max_calls if args.max_calls is not None else 900
        updated = backfill_trades(
            conn, logger, max_calls=max_calls, dry_run=args.dry_run
        )
        result.record("거래 백필", "success", rows=updated, duration=time.time() - t0)
    except Exception as e:
        logger.error(f"백필 배치 실패: {e}")
        result.record("백필 배치", "critical", error=str(e))
    finally:
        conn.close()


def run_ml(args, logger, result):
    """ML 재학습 파이프라인 (Phase 1-4).

    기본 dry-run: 학습·리포트만 수행하고 common_code 는 건드리지 않는다.
    --apply 명시 시에만 감쇠(decay)·넛지 가중치를 DB 에 반영한다 —
    점수 체계의 무단 변동을 막기 위한 안전장치.
    """
    import subprocess

    steps = [
        ("ML 학습 (train_scoring)", [sys.executable, "-m", "batch.ml.train_scoring"]),
        ("Hedonic 검증", [sys.executable, "-m", "batch.ml.hedonic_validation"]),
    ]
    apply_flag = getattr(args, "apply", False)
    curves_cmd = [sys.executable, "-m", "batch.ml.apply_curves"]
    weights_cmd = [sys.executable, "-m", "batch.ml.update_weights"]
    if apply_flag:
        curves_cmd.append("--apply")
    else:
        weights_cmd.append("--dry-run")
    steps.append(("감쇠 곡선 반영", curves_cmd))
    steps.append(("넛지 가중치 갱신", weights_cmd))

    try:
        for name, cmd in steps:
            t0 = time.time()
            proc = subprocess.run(cmd, capture_output=False)
            if proc.returncode != 0:
                result.record(name, "critical", error=f"exit {proc.returncode}")
                logger.error(f"{name} 실패 — 이후 단계 중단")
                return
            result.record(name, "success", duration=time.time() - t0)
    except Exception as e:
        # subprocess 스폰 실패 등 returncode 로 잡히지 않는 예외 — 다른 run_* 와 동일하게 구조화 보고
        logger.error(f"ML 파이프라인 실패: {e}")
        result.record("ML 파이프라인", "critical", error=str(e))


def run_building_register(args, logger, result):
    """건축물대장 표제부 수집 (라이프점수 Phase 2-1). 체크포인트 재개형."""
    from batch.annual.collect_building_register import collect_building_register

    conn = get_connection()
    try:
        t0 = time.time()
        # 기본 0 = 무제한 전수 수집. backfill 과 달리 900 캡을 두지 않음.
        max_calls = args.max_calls if args.max_calls is not None else 0
        stats = collect_building_register(conn, logger, max_calls=max_calls)
        result.record(
            "건축물대장 수집",
            "success",
            rows=stats["upserted"],
            duration=time.time() - t0,
        )
    except Exception as e:
        logger.error(f"건축물대장 배치 실패: {e}")
        result.record("건축물대장 배치", "critical", error=str(e))
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="집토리 배치 데이터 수집/갱신")
    parser.add_argument(
        "--type",
        choices=[
            "trade",
            "quarterly",
            "annual",
            "mgmt_cost",
            "kapt_refresh",
            "backfill",
            "ml",
            "building_register",
        ],
        required=True,
        help="배치 유형: trade(거래), quarterly(시설), annual(인구/범죄), mgmt_cost(관리비), kapt_refresh(K-APT 갱신), backfill(거래 백필), ml(재학습 파이프라인), building_register(건축물대장 표제부 수집)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="수집만 하고 DB 적재 생략"
    )
    parser.add_argument(
        "--region",
        default="metro",
        help="시설 수집 지역 (metro/all/시도명). quarterly 전용",
    )
    parser.add_argument(
        "--max-calls",
        type=int,
        default=None,
        help="최대 API 호출 수. backfill(거래 백필)/building_register(건축물대장 표제부) 공용. "
        "타입별 기본: backfill 900, building_register 0(무제한)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="ml 전용: 학습 결과(decay/가중치)를 common_code 에 반영 (기본 dry-run)",
    )
    args = parser.parse_args()

    logger = setup_logger()
    result = BatchResult()

    logger.info(f"배치 시작: {args.type} {'(dry-run)' if args.dry_run else ''}")

    if args.type == "trade":
        run_trade(args, logger, result)
    elif args.type == "quarterly":
        run_quarterly(args, logger, result)
    elif args.type == "annual":
        run_annual(args, logger, result)
    elif args.type == "mgmt_cost":
        run_mgmt_cost(args, logger, result)
    elif args.type == "kapt_refresh":
        run_kapt_refresh(args, logger, result)
    elif args.type == "backfill":
        run_backfill(args, logger, result)
    elif args.type == "ml":
        run_ml(args, logger, result)
    elif args.type == "building_register":
        run_building_register(args, logger, result)

    result.summary(logger)
    sys.exit(result.exit_code())


if __name__ == "__main__":
    main()
