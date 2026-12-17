"""거래 데이터 증분 수집 (매매 + 전월세).

시간 상한 (2026-08-17): 수집 루프에는 예산이 있고, 초과하면 남은 시군구를 남긴 채
**정상 반환**한다. 예외를 올리거나 프로세스가 죽으면 메모리에 모아둔 수집분이 전량
날아가기 때문이다(적재는 collect 가 반환한 뒤에 일어난다). 월 단위 재수집은 적재
시점의 dedupe 로 멱등이라, 남긴 몫은 다음 런이 그대로 이어받는다.

시작 오프셋 회전: 시군구 코드는 오름차순이라 예산에 걸려 잘리는 쪽이 늘 뒤쪽
(비수도권)이다. 고정되면 그 지역만 결손이 누적되므로 런마다 시작 지점을 옮긴다.

연결 불가 조기 중단 (2026-10-12): 연속 실패가 COLLECT_ABORT_CONSECUTIVE_FAILURES 에
닿으면 그 회차는 API 에 닿지 못하는 것으로 보고 접는다. 예산 초과와 같은 방식(정상
반환)이라 부분 수집분은 보존되며, 호출부(run_trade)가 이 경우를 실패로 올려 알림을 낸다.

비정상 응답 가시화 (2026-11-30): HTTP 200 이어도 정상 형식이 아닌 응답(resultCode ≠ 000,
XML 아님)은 사유를 로그하고 실패 콜로 센다 — 위 연속 실패 중단에 그대로 이어진다. 또한
정상 형식의 빈 결과는 호출 단위로 정상 0건과 구분되지 않으므로, 지난달 정상 응답이
COLLECT_EMPTY_MONTH_MIN_CALLS 이상인데 0건이면 원천 이상으로 표시하고 응답 샘플을 남긴다.
11/28~30 5회차가 호출 ~1,030건·실패 0·수집 0건으로 '성공' 처리된 사고의 재발 방지다.

순회 순서 (2026-12-17): 회전된 시군구마다 대상 월을 연달아 부른다(시군구 → 월). 예전에는
'최신 월 전체 → 지난달 전체' 순서라 예산이 잘리면 늘 지난달이 통째로 빠졌다 — 12/13 부터
실패율 11~14% 로 예산이 172~272/516 지점에서 소진되자 11월은 한 번도 수집되지 않았다.
지금은 잘려도 빠지는 것은 뒤쪽 일부 시군구(모든 월)이고, 시작 오프셋 회전이 다음 회차에
그 지역부터 다시 돈다.
"""

import time
import xml.etree.ElementTree as ET
import requests
from dataclasses import dataclass, field
from datetime import datetime

from batch.config import (
    COLLECT_ABORT_CONSECUTIVE_FAILURES,
    COLLECT_BUDGET_MINUTES,
    COLLECT_DB_HEARTBEAT_SECONDS,
    COLLECT_EMPTY_MONTH_MIN_CALLS,
    COLLECT_FAILURE_WARN_RATIO,
    COLLECT_LOOKBACK_MONTHS,
    DATA_GO_KR_API_KEY,
    DATA_GO_KR_RATE,
    DATA_GO_KR_RETRIES,
    DATA_GO_KR_RETRY_BACKOFF,
    DATA_GO_KR_TIMEOUT,
    RENT_URL,
    TRADE_URL,
)
from batch.db import get_district_codes, query_one
from batch.region_codes import api_query_codes, load_api_query_codes

# 회전 보폭. 소수라 시군구 수와 서로소가 되기 쉬워 전 구간을 고르게 돈다.
DISTRICT_ROTATION_STRIDE = 97

# 국토부 RTMS 정상 응답의 resultCode (구 API "00", 현 API "000")
OK_RESULT_CODES = ("00", "000")

# 로그에 남기는 응답 본문 발췌 길이 — 사후 원인 판별용 증거, 로그 폭주는 막는다.
RESPONSE_SNIPPET_CHARS = 300


@dataclass
class CollectStats:
    """수집 한 번의 관측치 — 실패가 조용히 묻히지 않게 호출부까지 올린다."""

    attempted: int = 0
    failed: int = 0
    districts_done: int = 0
    districts_total: int = 0
    budget_exceeded: bool = False
    start_offset: int = 0
    consecutive_failures: int = 0
    aborted_unreachable: bool = False
    # 월별 정상 응답 콜 수·수집 행 수 — 지난달 전부 0건(원천 이상) 판정용
    month_ok_calls: dict = field(default_factory=dict)
    month_rows: dict = field(default_factory=dict)
    # 월별 첫 0건 응답 발췌 — 원천 이상 판정 시 증거로 로그한다
    month_empty_sample: dict = field(default_factory=dict)
    empty_past_months: list = field(default_factory=list)
    # 월별 완료 시군구 수 — 예산 초과 시 어느 달이 얼마나 돌았는지 (월 굶주림 감시)
    month_points_done: dict = field(default_factory=dict)
    month_points_total: int = 0

    @property
    def failure_ratio(self) -> float:
        return self.failed / self.attempted if self.attempted else 0.0

    def count_call(self, succeeded: bool) -> None:
        """콜 결과를 집계한다. 성공하면 연속 실패 카운터가 리셋된다."""
        self.attempted += 1
        if succeeded:
            self.consecutive_failures = 0
            return
        self.failed += 1
        self.consecutive_failures += 1
        if self.consecutive_failures >= COLLECT_ABORT_CONSECUTIVE_FAILURES:
            self.aborted_unreachable = True

    def record_ok_response(self, month: str, row_count: int, body: str) -> None:
        """정상 응답 한 건의 월별 집계. 0건이면 그 달의 첫 응답 발췌를 보관한다."""
        self.month_ok_calls[month] = self.month_ok_calls.get(month, 0) + 1
        self.month_rows[month] = self.month_rows.get(month, 0) + row_count
        if row_count == 0 and month not in self.month_empty_sample:
            self.month_empty_sample[month] = _snippet(body)

    def find_empty_past_months(self, months: list) -> list:
        """지난달 이전(months[1:]) 중 정상 응답이 충분한데 0건인 달.

        months 는 최신 월부터다. 이번 달(months[0])은 월초에 전 지역 0건이 정상이라 뺀다.
        """
        return [
            m
            for m in months[1:]
            if self.month_ok_calls.get(m, 0) >= COLLECT_EMPTY_MONTH_MIN_CALLS
            and self.month_rows.get(m, 0) == 0
        ]


TRADE_COL_MAP = {
    "dealAmount": "dealAmount",
    "buildYear": "buildYear",
    "dealYear": "dealYear",
    "dealMonth": "dealMonth",
    "dealDay": "dealDay",
    "aptNm": "aptNm",
    "excluUseAr": "excluUseAr",
    "sggCd": "sggCd",
    "floor": "floor",
    "umdNm": "umdNm",
    "umdCd": "umdCd",
    "jibun": "jibun",
    "bonbun": "bonbun",
    "bubun": "bubun",
    "landCd": "landCd",
    "roadNm": "roadNm",
    "roadNmBonbun": "roadNmBonbun",
    "roadNmBubun": "roadNmBubun",
    "aptDong": "aptDong",
    "buyerGbn": "buyerGbn",
    "dealingGbn": "dealingGbn",
    "rgstDate": "rgstDate",
    "aptSeq": "aptSeq",
}

RENT_COL_MAP = {
    "deposit": "deposit",
    "monthlyRent": "monthlyRent",
    "excluUseAr": "excluUseAr",
    "aptNm": "aptNm",
    "floor": "floor",
    "dealYear": "dealYear",
    "dealMonth": "dealMonth",
    "dealDay": "dealDay",
    "sggCd": "sggCd",
    "umdNm": "umdNm",
    "jibun": "jibun",
    "roadnm": "roadNm",
    "roadnmbonbun": "roadNmBonbun",
    "roadnmbubun": "roadNmBubun",
    "contractType": "contractType",
    "contractTerm": "contractTerm",
    "preDeposit": "preDeposit",
    "preMonthlyRent": "preMonthlyRent",
    "useRRRight": "useRRRight",
    "buildYear": "buildYear",
    "aptSeq": "aptSeq",
}


def _call_api(url, lawd_cd, deal_ymd, logger, retries=DATA_GO_KR_RETRIES):
    """실패하면 None. **반드시 사유를 로그한다** — 조용한 결손 금지 (2026-08-17).

    이전에는 예외를 잡아 그냥 None 을 반환했고, 호출부는 _parse_xml(None) → [] 로
    흡수했다. 그래서 수집이 일부 시군구를 통째로 빠뜨려도 로그가 한 줄도 남지 않았고,
    성공으로 끝난 런조차 결손을 품고 있었는지 사후 확인이 불가능했다.
    """
    params = {
        "serviceKey": DATA_GO_KR_API_KEY,
        "LAWD_CD": lawd_cd,
        "DEAL_YMD": deal_ymd,
        "pageNo": "1",
        "numOfRows": "10000",
    }
    last_error = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, params=params, timeout=DATA_GO_KR_TIMEOUT)
            resp.raise_for_status()
            return resp.text
        except Exception as e:
            last_error = e
            if attempt < retries - 1:
                time.sleep(DATA_GO_KR_RETRY_BACKOFF * (2**attempt))
    logger.warning(
        f"수집 실패 {lawd_cd}/{deal_ymd} — {retries}회 시도 후 포기: "
        f"{type(last_error).__name__}: {last_error}"
    )
    return None


def _log_unreachable_abort(stats, logger):
    logger.warning(
        f"연속 실패 {stats.consecutive_failures}콜 — API 연결 불가로 보고 "
        f"{stats.districts_done}/{stats.districts_total} 지점에서 수집을 중단합니다. "
        "수집분은 그대로 적재하며, 남은 몫은 다음 런이 이어받습니다."
    )


def _rotate(codes, offset):
    if not codes:
        return list(codes)
    offset %= len(codes)
    return list(codes[offset:]) + list(codes[:offset])


def _rotation_offset(total, now=None):
    """런마다 수집 시작 지점을 옮긴다.

    12시간 주기(03/15 UTC)라 하루 2회를 서로 다른 지점에서 시작시켜야 하므로
    날짜뿐 아니라 오전/오후도 순번에 넣는다. DB 커서를 두지 않는 이유는 상태
    저장 없이도 결손 고착만 막으면 충분하기 때문이다 — 남긴 몫의 회수는 월
    재수집이 멱등이라 이미 보장된다.
    """
    if total <= 0:
        return 0
    now = now or datetime.now()
    half = 0 if now.hour < 12 else 1
    sequence = now.toordinal() * 2 + half
    return (sequence * DISTRICT_ROTATION_STRIDE) % total


@dataclass(frozen=True)
class ApiResponse:
    """파싱 결과. error 가 None 이면 정상 응답이다(0건 포함)."""

    rows: list
    error: str | None = None


def _snippet(text) -> str:
    return " ".join(str(text).split())[:RESPONSE_SNIPPET_CHARS]


def _error_reason(root) -> str:
    """원천 형식(resultCode/resultMsg)과 게이트웨이 형식(errMsg/returnReasonCode) 모두."""
    parts = [
        f"{tag}={root.findtext(f'.//{tag}')}"
        for tag in ("resultCode", "resultMsg", "errMsg", "returnReasonCode")
        if root.findtext(f".//{tag}") is not None
    ]
    return " ".join(parts) if parts else "resultCode 없음"


def _parse_response(xml_text, col_map) -> ApiResponse:
    if not xml_text:
        return ApiResponse([], "빈 응답 본문")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return ApiResponse([], f"XML 파싱 불가: {_snippet(xml_text)}")
    if root.findtext(".//resultCode") not in OK_RESULT_CODES:
        return ApiResponse([], f"{_error_reason(root)} — {_snippet(xml_text)}")
    rows = []
    for item in root.findall(".//item"):
        row = {}
        for tag, col in col_map.items():
            el = item.find(tag)
            row[col] = el.text.strip() if el is not None and el.text else ""
        rows.append(row)
    return ApiResponse(rows)


def _parse_xml(xml_text, col_map):
    """행만 반환하는 하위 호환 래퍼 — 오류 사유를 버린다.

    일회성 수집 도구(initial_collect·backfill·recollect)용. 정기 수집(collect_trades)은
    _fetch_rows 로 오류를 실패 콜로 집계한다. 도구 쪽 전환은 별도 작업.
    """
    return _parse_response(xml_text, col_map).rows


def _fetch_rows(url, code, month, col_map, stats, logger):
    """한 콜을 호출·파싱·집계한다. 실패(연결·비정상 응답)는 사유를 남기고 [] 반환."""
    xml = _call_api(url, code, month, logger)
    if xml is None:  # 사유는 _call_api 가 이미 로그했다
        stats.count_call(False)
        return []
    resp = _parse_response(xml, col_map)
    if resp.error:
        logger.warning(f"비정상 응답 {code}/{month} — {resp.error}")
        stats.count_call(False)
        return []
    stats.count_call(True)
    stats.record_ok_response(month, len(resp.rows), xml)
    return resp.rows


def collection_points(codes, months):
    """수집 순회 순서: 시군구마다 대상 월을 연달아 (codes 는 회전된 순서, months 는 최신 월부터).

    월을 바깥 루프로 두면 예산이 잘릴 때 늘 지난달이 통째로 빠진다(모듈 docstring).
    """
    return [(code, month) for code in codes for month in months]


def _shift_month(ym, delta):
    """YYYYMM 정수를 delta 개월 이동."""
    index = (ym // 100) * 12 + (ym % 100 - 1) + delta
    return (index // 12) * 100 + index % 12 + 1


def collection_months(last_ym, now, lookback=COLLECT_LOOKBACK_MONTHS):
    """수집 대상 월 목록(YYYYMM 문자열, **최신 월부터**). 순수 함수.

    시작 월 = min(DB 최신 계약월, 이번 달 - lookback).
    - lookback: 지난달 계약의 지연 신고(기한 30일)를 매 회차 회수한다.
    - DB 최신 계약월: 배치가 오래 멈췄을 때 그 사이 월을 따라잡는다.
    최신 월부터 도는 이유: 예산 초과로 잘려도 이번 달 거래가 먼저 확보된다.
    """
    cur_ym = now.year * 100 + now.month
    start_ym = min(last_ym, _shift_month(cur_ym, -lookback))
    months = []
    ym = cur_ym
    while ym >= start_ym:
        months.append(str(ym))
        ym = _shift_month(ym, -1)
    return months


def _get_collection_months(conn):
    """DB 최신 계약월을 조회해 collection_months 로 수집 대상 월을 정한다."""
    row = query_one(
        conn, "SELECT MAX(deal_year * 100 + deal_month) as last_ym FROM trade_history"
    )
    last_ym = row["last_ym"] if row and row["last_ym"] else 201601
    return collection_months(last_ym, datetime.now())


class DbKeepAlive:
    """수집 중 유휴 커넥션을 살려 둔다 (COLLECT_DB_HEARTBEAT_SECONDS 참고).

    ping 은 SELECT 1 + commit — 세션을 활동 상태로 두고, 수집 전 조회가 열어 둔
    트랜잭션도 닫는다. 세션 advisory lock 은 commit 과 무관하게 유지된다.
    """

    def __init__(self, conn, interval):
        self.conn = conn
        self.interval = interval
        self.last_ping = None
        self.pings = 0

    def ping(self, now):
        cur = self.conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        self.conn.commit()
        self.last_ping = now
        self.pings += 1

    def ping_if_due(self, now):
        if self.last_ping is None or now - self.last_ping >= self.interval:
            self.ping(now)


def collect_trades(
    conn, logger, dry_run=False, *, budget_seconds=None, clock=time.monotonic, now=None
):
    """거래 데이터 증분 수집. (trade_rows, rent_rows, stats) 반환.

    예산을 넘기면 남은 시군구를 남긴 채 정상 반환한다 (모듈 docstring 참고).
    """
    # 내부 구코드 → 국토부 API 가 실제로 응답하는 조회 코드 (ADR-013 부기, 2026-11-26).
    # 응답의 신코드 sggCd 는 load_trades 가 다시 구코드로 정규화한다.
    internal_codes = get_district_codes(conn)
    codes = api_query_codes(internal_codes, load_api_query_codes(conn))
    months = _get_collection_months(conn)

    offset = _rotation_offset(len(codes), now)
    codes = _rotate(codes, offset)

    budget = COLLECT_BUDGET_MINUTES * 60 if budget_seconds is None else budget_seconds
    deadline = clock() + budget
    stats = CollectStats(
        districts_total=len(codes) * len(months),
        start_offset=offset,
        month_points_total=len(codes),
        # 0 으로 시작해야 한 지점도 못 돈 달이 요약에서 사라지지 않는다
        month_points_done={m: 0 for m in months},
    )

    logger.info(
        f"수집 대상: {len(codes)}개 시군구 x {len(months)}개월 ({months[-1]}~{months[0]}, 시군구마다 최신 월부터) "
        f"— 시작 오프셋 {offset}, 예산 {budget / 60:.0f}분"
    )

    trade_rows = []
    rent_rows = []

    keepalive = DbKeepAlive(conn, COLLECT_DB_HEARTBEAT_SECONDS)
    for code, month in collection_points(codes, months):
        now_t = clock()
        if now_t >= deadline:
            stats.budget_exceeded = True
            logger.warning(
                f"수집 예산 {budget / 60:.0f}분 초과 — "
                f"{stats.districts_done}/{stats.districts_total} 지점에서 중단합니다. "
                "수집분은 그대로 적재하며, 남은 몫은 다음 런이 이어받습니다."
            )
            break
        keepalive.ping_if_due(now_t)

        # 매매
        trade_rows.extend(
            _fetch_rows(TRADE_URL, code, month, TRADE_COL_MAP, stats, logger)
        )
        time.sleep(DATA_GO_KR_RATE)
        if stats.aborted_unreachable:
            _log_unreachable_abort(stats, logger)
            break

        # 전월세
        rent_rows.extend(
            _fetch_rows(RENT_URL, code, month, RENT_COL_MAP, stats, logger)
        )
        time.sleep(DATA_GO_KR_RATE)
        if stats.aborted_unreachable:
            _log_unreachable_abort(stats, logger)
            break

        stats.districts_done += 1
        stats.month_points_done[month] = stats.month_points_done.get(month, 0) + 1

    logger.info(
        "월별 진행: "
        + " · ".join(
            f"{m} {stats.month_points_done.get(m, 0)}/{stats.month_points_total}"
            for m in months
        )
    )
    logger.info(
        f"수집 완료: 매매 {len(trade_rows):,}건, 전월세 {len(rent_rows):,}건 — "
        f"호출 {stats.attempted:,}건 중 실패 {stats.failed:,}건 "
        f"({stats.failure_ratio:.1%})"
    )
    if stats.failure_ratio >= COLLECT_FAILURE_WARN_RATIO:
        logger.warning(
            f"수집 실패율 {stats.failure_ratio:.1%} — 실패 콜은 정상 콜보다 수십 배 비싸 "
            "예산 초과의 선행 지표입니다. API 상태를 확인하세요."
        )
    stats.empty_past_months = stats.find_empty_past_months(months)
    for month in stats.empty_past_months:
        logger.warning(
            f"원천 이상 의심 {month} — 정상 응답 {stats.month_ok_calls[month]:,}콜인데 0건. "
            f"응답 샘플: {stats.month_empty_sample.get(month, '')}"
        )
    return trade_rows, rent_rows, stats
