"""거래 수집 배치의 시간 상한·실패 가시성 테스트 (DB·네트워크 불요).

배경 (2026-08-17 실측): 같은 작업량(254 시군구 × 1개월)이 8/16 에는 수집 9분 12초로
끝났는데 8/17 에는 59분을 넘겨 60분 벽에서 강제 종료됐다. 작업량 증가가 아니라
**실패 경로가 비싸서** 생기는 폭발이었다 — 정상 콜 1.09초 vs 실패 콜 92초
(30초 timeout × 3회 + 백오프). 508콜 중 33콜(6%)만 재시도를 소진하면 60분을 넘긴다.

게다가 그 실패는 로그 없이 None → [] 로 흡수돼 관측조차 되지 않았다.
"""

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from batch.config import (  # noqa: E402
    COLLECT_ABORT_CONSECUTIVE_FAILURES,
    COLLECT_BUDGET_MINUTES,
    COLLECT_EMPTY_MONTH_MIN_CALLS,
    DATA_GO_KR_RETRIES,
    DATA_GO_KR_TIMEOUT,
)
from batch.trade import collect_trades as mod  # noqa: E402


def ok_xml(n_items=1):
    """국토부 RTMS 정상 응답 형식 — 0건도 resultCode 000 + <items/> + totalCount 0 이다(실측)."""
    items = "".join(
        f"<item><aptNm>단지{i}</aptNm><dealAmount>10,000</dealAmount></item>"
        for i in range(n_items)
    )
    body = f"<items>{items}</items>" if n_items else "<items/>"
    return (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?><response><header>'
        "<resultCode>000</resultCode><resultMsg>OK</resultMsg></header><body>"
        f"{body}<numOfRows>10000</numOfRows><pageNo>1</pageNo>"
        f"<totalCount>{n_items}</totalCount></body></response>"
    )


# data.go.kr 게이트웨이 오류 형식 (2026-11-30 러너 실측 — resultCode 요소가 없다)
GATEWAY_ERROR_XML = (
    '<?xml version="1.0" encoding="UTF-8"?><OpenAPI_ServiceResponse><cmmMsgHeader>'
    "<errMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</errMsg>"
    "<returnAuthMsg>등록되지 않은 서비스키</returnAuthMsg>"
    "<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"
)

PROVIDER_ERROR_XML = (
    '<?xml version="1.0" encoding="utf-8"?><response><header>'
    "<resultCode>99</resultCode><resultMsg>SERVICE ERROR</resultMsg></header></response>"
)


class FakeLogger:
    def __init__(self):
        self.records = []

    def info(self, msg):
        self.records.append(("info", str(msg)))

    def warning(self, msg):
        self.records.append(("warning", str(msg)))

    def error(self, msg):
        self.records.append(("error", str(msg)))

    def text(self, level=None):
        return "\n".join(m for lv, m in self.records if level is None or lv == level)


class StepClock:
    """호출할 때마다 step 초씩 흐르는 결정론적 시계."""

    def __init__(self, step):
        self.now = 0.0
        self.step = step

    def __call__(self):
        value = self.now
        self.now += self.step
        return value


class TestCallApiFailureVisibility(unittest.TestCase):
    """실패가 조용히 빈 결과로 흡수되면 안 된다 — 그게 이번 사고를 깜깜하게 만들었다."""

    def test_failure_is_logged_with_reason(self):
        logger = FakeLogger()
        with (
            patch.object(mod.requests, "get", side_effect=RuntimeError("boom")),
            patch.object(mod.time, "sleep"),
        ):
            result = mod._call_api("http://x", "11680", "202608", logger)
        self.assertIsNone(result)
        text = logger.text("warning")
        self.assertIn("11680", text)
        self.assertIn("202608", text)
        self.assertIn("boom", text, "실패 사유가 로그에 남지 않는다")

    def test_worst_case_cost_uses_bounded_constants(self):
        """최악 콜 비용 = timeout × retries + 백오프. 상수로 묶여 있어야 한다."""
        logger = FakeLogger()
        timeouts = []

        def fake_get(url, params=None, timeout=None):
            timeouts.append(timeout)
            raise RuntimeError("boom")

        with (
            patch.object(mod.requests, "get", fake_get),
            patch.object(mod.time, "sleep"),
        ):
            mod._call_api("http://x", "11680", "202608", logger)

        self.assertEqual(len(timeouts), DATA_GO_KR_RETRIES)
        self.assertTrue(all(t == DATA_GO_KR_TIMEOUT for t in timeouts))
        worst_case = DATA_GO_KR_TIMEOUT * DATA_GO_KR_RETRIES
        self.assertLess(
            worst_case, 60, "실패 콜 하나가 1분을 넘으면 소수 실패로도 예산이 터진다"
        )

    def test_success_returns_body_without_retry(self):
        logger = FakeLogger()

        class Resp:
            text = "<xml/>"

            def raise_for_status(self):
                pass

        calls = []

        def fake_get(url, params=None, timeout=None):
            calls.append(url)
            return Resp()

        with patch.object(mod.requests, "get", fake_get):
            result = mod._call_api("http://x", "11680", "202608", logger)
        self.assertEqual(result, "<xml/>")
        self.assertEqual(len(calls), 1)


class TestRotation(unittest.TestCase):
    """예산에 걸릴 때 잘리는 쪽이 늘 같으면 그 지역만 결손이 고착된다.

    시군구 코드는 오름차순이라 뒤쪽은 항상 비수도권이다.
    """

    def test_rotation_preserves_every_code(self):
        codes = [f"{i:05d}" for i in range(254)]
        for offset in (0, 1, 97, 253):
            rotated = mod._rotate(codes, offset)
            self.assertEqual(sorted(rotated), sorted(codes))
            self.assertEqual(len(rotated), len(codes))

    def test_rotation_starts_at_offset(self):
        codes = ["a", "b", "c", "d"]
        self.assertEqual(mod._rotate(codes, 2), ["c", "d", "a", "b"])

    def test_offset_differs_between_runs_of_same_day(self):
        """하루 2회(03/15 UTC)가 같은 지점에서 시작하면 회전이 무의미하다."""
        morning = mod._rotation_offset(254, datetime(2026, 8, 17, 3, 0))
        evening = mod._rotation_offset(254, datetime(2026, 8, 17, 15, 0))
        self.assertNotEqual(morning, evening)

    def test_offset_differs_across_days(self):
        today = mod._rotation_offset(254, datetime(2026, 8, 17, 3, 0))
        tomorrow = mod._rotation_offset(254, datetime(2026, 8, 18, 3, 0))
        self.assertNotEqual(today, tomorrow)

    def test_offset_covers_whole_range_over_time(self):
        """며칠 안에 앞쪽·뒤쪽이 골고루 시작 지점이 돼야 결손이 고착되지 않는다."""
        seen = {
            mod._rotation_offset(254, datetime(2026, 8, d, h, 0))
            for d in range(1, 29)
            for h in (3, 15)
        }
        self.assertGreater(len(seen), 40, f"회전 폭이 좁다: {len(seen)}개 지점")

    def test_offset_is_safe_for_empty_code_list(self):
        self.assertEqual(mod._rotation_offset(0, datetime(2026, 8, 17, 3, 0)), 0)


class TestCollectBudget(unittest.TestCase):
    def _run(self, *, codes, budget_seconds, step, fail_codes=(), conn=None):
        logger = FakeLogger()
        conn = conn or FakeConn()

        def fake_call(url, code, month, log, **kwargs):
            return None if code in fail_codes else ok_xml(1)

        with (
            patch.object(mod, "get_district_codes", return_value=list(codes)),
            patch.object(mod, "load_api_query_codes", return_value={}),
            patch.object(mod, "_get_collection_months", return_value=["202608"]),
            patch.object(mod, "_call_api", fake_call),
            patch.object(mod.time, "sleep"),
        ):
            trade_rows, rent_rows, stats = mod.collect_trades(
                conn=conn,
                logger=logger,
                budget_seconds=budget_seconds,
                clock=StepClock(step),
                now=datetime(2026, 8, 17, 3, 0),
            )
        return trade_rows, rent_rows, stats, logger

    def test_within_budget_collects_every_district(self):
        codes = [f"{i:05d}" for i in range(10)]
        trade_rows, rent_rows, stats, logger = self._run(
            codes=codes, budget_seconds=10_000, step=1
        )
        self.assertFalse(stats.budget_exceeded)
        self.assertEqual(stats.districts_done, 10)
        self.assertEqual(len(trade_rows), 10)
        self.assertEqual(len(rent_rows), 10)

    def test_budget_exceeded_returns_partial_instead_of_hanging(self):
        """예산을 넘기면 예외가 아니라 **정상 반환**이어야 한다.

        그래야 적재·점수 재계산 등 후속 단계가 실행되고 부분 수집분이 보존된다.
        (지금까지는 60분 벽에서 프로세스가 죽어 수집분이 전량 날아갔다.)
        """
        codes = [f"{i:05d}" for i in range(10)]
        trade_rows, _, stats, logger = self._run(
            codes=codes, budget_seconds=25, step=10
        )
        self.assertTrue(stats.budget_exceeded)
        self.assertEqual(stats.districts_done, 2)
        self.assertEqual(len(trade_rows), 2, "수집한 만큼은 반환돼야 한다")
        warning = logger.text("warning")
        self.assertIn("2/10", warning, "어디서 멈췄는지 로그에 없다")

    def test_failed_calls_are_counted_and_surfaced(self):
        codes = [f"{i:05d}" for i in range(10)]
        _, _, stats, logger = self._run(
            codes=codes, budget_seconds=10_000, step=1, fail_codes={"00003", "00007"}
        )
        # 시군구당 매매·전월세 2콜 → 실패 시군구 2곳이면 4콜 실패
        self.assertEqual(stats.failed, 4)
        self.assertEqual(stats.attempted, 20)
        self.assertIn("실패", logger.text(), "실패 건수가 요약에 없다")

    def test_default_budget_leaves_room_under_job_wall(self):
        """수집 예산 + 후속 단계가 워크플로 timeout-minutes(60) 안에 들어와야 한다.

        실측: 후속 단계(적재·가격 재계산·저평가·신규 등록)가 약 7분.
        """
        self.assertLessEqual(COLLECT_BUDGET_MINUTES + 7, 60)


class TestUnreachableAbort(unittest.TestCase):
    """연결 불가 회차는 예산을 다 쓰지 말고 빨리 접어야 한다 (2026-10-12).

    실측: 9/20~10/12 약 44회 중 10회가 apis.data.go.kr ConnectTimeout **100%** 로
    35분 예산을 소진하고 0건 적재 — 그런데 워크플로는 success 였다. 실패는 항상
    0% 아니면 100% 라(회차마다 다른 러너 IP 가 방화벽에 드롭되는 것으로 추정)
    연속 실패가 몇 콜 이어지면 그 회차는 회복되지 않는다.
    """

    _run = TestCollectBudget._run

    def test_all_failing_run_aborts_after_threshold(self):
        codes = [f"{i:05d}" for i in range(50)]
        _, _, stats, logger = self._run(
            codes=codes, budget_seconds=10_000, step=1, fail_codes=set(codes)
        )
        self.assertTrue(stats.aborted_unreachable)
        self.assertEqual(stats.attempted, COLLECT_ABORT_CONSECUTIVE_FAILURES)
        self.assertLess(stats.districts_done, len(codes))
        self.assertIn("연속", logger.text("warning"), "중단 사유가 로그에 없다")

    def test_sporadic_failures_do_not_abort(self):
        """성공 콜이 끼면 연속 카운터가 리셋된다 — 산발 실패는 예전처럼 허용."""
        codes = [f"{i:05d}" for i in range(50)]
        every_other = {c for i, c in enumerate(codes) if i % 2}
        _, _, stats, _ = self._run(
            codes=codes, budget_seconds=10_000, step=1, fail_codes=every_other
        )
        self.assertFalse(stats.aborted_unreachable)
        self.assertEqual(stats.districts_done, len(codes))

    def test_mid_run_outage_keeps_collected_rows(self):
        """도중에 끊겨도 예외가 아니라 정상 반환 — 그때까지 수집분은 적재 대상이다."""
        codes = [f"{i:05d}" for i in range(50)]
        # 수집은 회전된 순서로 돈다 — 앞의 2곳만 성공하도록 회전 순서 기준으로 고른다
        offset = mod._rotation_offset(len(codes), datetime(2026, 8, 17, 3, 0))
        visit_order = mod._rotate(codes, offset)
        trade_rows, _, stats, _ = self._run(
            codes=codes,
            budget_seconds=10_000,
            step=1,
            fail_codes=set(visit_order[2:]),
        )
        self.assertTrue(stats.aborted_unreachable)
        self.assertEqual(len(trade_rows), 2)

    def test_threshold_is_far_below_budget(self):
        """임계값만큼의 실패 콜(최악 31초씩)이 예산의 작은 일부여야 의미가 있다."""
        worst_call = DATA_GO_KR_TIMEOUT * DATA_GO_KR_RETRIES + 1
        abort_cost = COLLECT_ABORT_CONSECUTIVE_FAILURES * worst_call
        self.assertLess(abort_cost, COLLECT_BUDGET_MINUTES * 60 / 5)


class TestRunTradeReportsUnreachable(unittest.TestCase):
    """연결 불가 중단은 수집 단계를 failed 로 올려 워크플로를 실패시켜야 한다.

    예산 초과는 설계된 동작이라 success 를 유지하지만, 연결 불가는 알림이 와야 한다.
    """

    def _run_trade(self, stats):
        from batch import run as run_mod
        from batch.logger import BatchResult

        result = BatchResult()
        args = type("Args", (), {"dry_run": True})()
        with (
            patch.object(run_mod, "get_connection", return_value=FakeConn()),
            patch.object(mod, "collect_trades", return_value=([], [], stats)),
            patch("batch.trade.trade_keys.try_trade_write_lock", return_value=True),
        ):
            run_mod.run_trade(args, FakeLogger(), result)
        return result

    def test_unreachable_abort_fails_the_batch(self):
        stats = mod.CollectStats(attempted=6, failed=6, aborted_unreachable=True)
        result = self._run_trade(stats)
        step = next(s for s in result.steps if s["step"] == "거래 데이터 수집")
        self.assertEqual(step["status"], "failed")
        self.assertIn("연결 불가", step["error"])
        self.assertEqual(result.exit_code(), 1)

    def test_empty_past_month_fails_the_batch(self):
        stats = mod.CollectStats(attempted=1_000, empty_past_months=["202610"])
        result = self._run_trade(stats)
        step = next(s for s in result.steps if s["step"] == "거래 데이터 수집")
        self.assertEqual(step["status"], "failed")
        self.assertIn("202610", step["error"])
        self.assertEqual(result.exit_code(), 1)

    def test_budget_exceeded_note_shows_month_progress(self):
        stats = mod.CollectStats(
            attempted=100,
            budget_exceeded=True,
            month_points_done={"202612": 120, "202611": 119},
            month_points_total=258,
        )
        result = self._run_trade(stats)
        step = next(s for s in result.steps if s["step"] == "거래 데이터 수집")
        self.assertEqual(step["status"], "success")
        self.assertIn("202611 119/258", step["error"])

    def test_budget_exceeded_alone_stays_success(self):
        stats = mod.CollectStats(attempted=100, budget_exceeded=True)
        result = self._run_trade(stats)
        step = next(s for s in result.steps if s["step"] == "거래 데이터 수집")
        self.assertEqual(step["status"], "success")
        self.assertEqual(result.exit_code(), 0)


class TestMonthStarvation(unittest.TestCase):
    """예산이 잘려도 지난달이 굶으면 안 된다 (2026-12-17 실측).

    12/13 부터 러너 RemoteDisconnected 11~14% 로 예산이 172~272/516 지점에서 소진됐다.
    순회가 '최신 월 전체 → 지난달 전체' 라 12월도 못 마치고 끝나 11월은 12/13 이후
    한 번도 수집되지 않았다(지연 신고 매매 879·전월세 2,729건 미적재). 회전은 시군구
    안에서만 돌아 이 굶주림을 막지 못했다.
    """

    def _run(self, *, codes, months, budget_seconds, step):
        calls = []

        def fake_call(url, code, month, log, **kwargs):
            calls.append((code, month))
            return ok_xml(1)

        with (
            patch.object(mod, "get_district_codes", return_value=list(codes)),
            patch.object(mod, "load_api_query_codes", return_value={}),
            patch.object(mod, "_get_collection_months", return_value=list(months)),
            patch.object(mod, "_call_api", fake_call),
            patch.object(mod.time, "sleep"),
        ):
            _, _, stats = mod.collect_trades(
                conn=FakeConn(),
                logger=FakeLogger(),
                budget_seconds=budget_seconds,
                clock=StepClock(step),
                now=datetime(2026, 12, 17, 3, 0),
            )
        return calls, stats

    def test_한_지역의_월을_연달아_수집한다(self):
        points = mod.collection_points(["A", "B"], ["202612", "202611"])
        self.assertEqual(
            points,
            [("A", "202612"), ("A", "202611"), ("B", "202612"), ("B", "202611")],
        )

    def test_예산이_잘려도_모든_월이_고르게_수집된다(self):
        codes = [f"{i:05d}" for i in range(10)]
        _, stats = self._run(
            codes=codes, months=["202612", "202611"], budget_seconds=10, step=1
        )
        self.assertTrue(stats.budget_exceeded)
        done = stats.month_points_done
        self.assertGreater(
            done.get("202611", 0), 0, "지난달이 한 지점도 수집되지 않았다"
        )
        self.assertLessEqual(abs(done["202612"] - done["202611"]), 1)

    def test_같은_지역의_매매_전월세가_월마다_호출된다(self):
        calls, _ = self._run(
            codes=["00001"], months=["202612", "202611"], budget_seconds=100, step=0
        )
        self.assertEqual(
            calls,
            [("00001", "202612")] * 2 + [("00001", "202611")] * 2,
        )

    def test_한_지점도_못_돈_달도_0으로_남는다(self):
        """굶은 달이 요약에서 빠지면 감시가 무의미하다."""
        _, stats = self._run(
            codes=["00001"], months=["202612", "202611"], budget_seconds=1, step=1
        )
        self.assertEqual(stats.month_points_done.get("202611"), 0)

    def test_월별_진행이_통계에_남는다(self):
        codes = [f"{i:05d}" for i in range(4)]
        _, stats = self._run(
            codes=codes, months=["202612", "202611"], budget_seconds=100, step=0
        )
        self.assertEqual(stats.month_points_done, {"202612": 4, "202611": 4})
        self.assertEqual(stats.month_points_total, 4)


class TestParseResponse(unittest.TestCase):
    """비정상 응답이 '0건'으로 흡수되면 안 된다 (2026-11-28~30 무음 0건 5회차).

    HTTP 200 이지만 정상 형식이 아닌 응답은 오류 사유와 함께 돌려줘야 호출부가 실패로
    집계하고 로그를 남길 수 있다. 정상 0건(resultCode 000 + totalCount 0)과 구분된다.
    """

    def test_정상_응답은_행과_오류없음(self):
        resp = mod._parse_response(ok_xml(2), mod.TRADE_COL_MAP)
        self.assertIsNone(resp.error)
        self.assertEqual(len(resp.rows), 2)
        self.assertEqual(resp.rows[0]["aptNm"], "단지0")

    def test_정상_0건은_오류가_아니다(self):
        resp = mod._parse_response(ok_xml(0), mod.TRADE_COL_MAP)
        self.assertIsNone(resp.error)
        self.assertEqual(resp.rows, [])

    def test_원천_오류코드는_코드와_메시지를_돌려준다(self):
        resp = mod._parse_response(PROVIDER_ERROR_XML, mod.TRADE_COL_MAP)
        self.assertEqual(resp.rows, [])
        self.assertIn("99", resp.error)
        self.assertIn("SERVICE ERROR", resp.error)

    def test_게이트웨이_오류형식도_사유를_돌려준다(self):
        resp = mod._parse_response(GATEWAY_ERROR_XML, mod.TRADE_COL_MAP)
        self.assertIn("SERVICE_KEY_IS_NOT_REGISTERED_ERROR", resp.error)
        self.assertIn("30", resp.error)

    def test_XML_이_아니면_본문_앞부분을_돌려준다(self):
        resp = mod._parse_response("<html>점검 중입니다</html", mod.TRADE_COL_MAP)
        self.assertIn("점검 중", resp.error)

    def test_본문_발췌는_길이가_제한된다(self):
        resp = mod._parse_response("x" * 10_000, mod.TRADE_COL_MAP)
        self.assertLess(len(resp.error), 1_000)

    def test_parse_xml_은_하위호환으로_행만_돌려준다(self):
        self.assertEqual(len(mod._parse_xml(ok_xml(3), mod.TRADE_COL_MAP)), 3)
        self.assertEqual(mod._parse_xml(PROVIDER_ERROR_XML, mod.TRADE_COL_MAP), [])
        self.assertEqual(mod._parse_xml(None, mod.TRADE_COL_MAP), [])


class TestAbnormalResponseCollect(unittest.TestCase):
    """수집 루프가 비정상 응답과 '지난달 전부 0건'을 드러내야 한다."""

    def _run(self, respond, *, codes, months=("202611", "202610")):
        logger = FakeLogger()
        with (
            patch.object(mod, "get_district_codes", return_value=list(codes)),
            patch.object(mod, "load_api_query_codes", return_value={}),
            patch.object(mod, "_get_collection_months", return_value=list(months)),
            patch.object(
                mod,
                "_call_api",
                lambda url, code, month, log, **kw: respond(code, month),
            ),
            patch.object(mod.time, "sleep"),
        ):
            trade_rows, rent_rows, stats = mod.collect_trades(
                conn=FakeConn(),
                logger=logger,
                budget_seconds=10_000,
                clock=StepClock(0),
                now=datetime(2026, 11, 30, 3, 0),
            )
        return trade_rows, rent_rows, stats, logger

    def test_비정상_응답은_실패로_집계되고_사유가_로그에_남는다(self):
        codes = [f"{i:05d}" for i in range(10)]
        bad = {"00004"}
        _, _, stats, logger = self._run(
            lambda code, month: PROVIDER_ERROR_XML if code in bad else ok_xml(1),
            codes=codes,
        )
        self.assertEqual(stats.failed, 4, "2개월 × 매매·전월세")
        self.assertIn("resultCode", logger.text("warning"))
        self.assertIn("00004", logger.text("warning"))

    def test_전부_비정상이면_연속_실패로_조기_중단한다(self):
        codes = [f"{i:05d}" for i in range(50)]
        _, _, stats, _ = self._run(lambda code, month: GATEWAY_ERROR_XML, codes=codes)
        self.assertTrue(stats.aborted_unreachable)
        self.assertEqual(stats.attempted, COLLECT_ABORT_CONSECUTIVE_FAILURES)

    def test_지난달이_전부_0건이면_원천_이상으로_표시한다(self):
        """11/28~30 실측: 호출 ~1,030건 실패 0, 수집 0건 — 이게 성공으로 끝났다."""
        codes = [f"{i:05d}" for i in range(COLLECT_EMPTY_MONTH_MIN_CALLS)]
        _, _, stats, logger = self._run(lambda code, month: ok_xml(0), codes=codes)
        self.assertEqual(stats.empty_past_months, ["202610"])
        self.assertFalse(stats.aborted_unreachable)
        warning = logger.text("warning")
        self.assertIn("202610", warning)
        self.assertIn("totalCount", warning, "응답 샘플이 로그에 없다 — 사후 증거")

    def test_이번달만_0건이면_월초_정상으로_본다(self):
        codes = [f"{i:05d}" for i in range(COLLECT_EMPTY_MONTH_MIN_CALLS)]
        _, _, stats, logger = self._run(
            lambda code, month: ok_xml(0) if month == "202611" else ok_xml(1),
            codes=codes,
        )
        self.assertEqual(stats.empty_past_months, [])

    def test_지난달_호출이_기준_미만이면_판정하지_않는다(self):
        """0건 시군구가 회전 순서상 몰려 있을 수 있다 — 표본이 작으면 단정하지 않는다."""
        codes = [f"{i:05d}" for i in range(COLLECT_EMPTY_MONTH_MIN_CALLS // 2 - 1)]
        _, _, stats, _ = self._run(lambda code, month: ok_xml(0), codes=codes)
        self.assertEqual(stats.empty_past_months, [])

    def test_지난달에_한_건이라도_있으면_정상(self):
        codes = [f"{i:05d}" for i in range(COLLECT_EMPTY_MONTH_MIN_CALLS)]
        _, _, stats, _ = self._run(
            lambda code, month: ok_xml(1) if code == "00007" else ok_xml(0),
            codes=codes,
        )
        self.assertEqual(stats.empty_past_months, [])

    def test_기준값은_한달_호출수보다_작고_정상_0건_지역보다_크다(self):
        """실측(2026-08~10): 지난달 매매·전월세 모두 0건 시군구 30~35곳(≤70콜) / 259곳(518콜)."""
        measured_zero_calls = 35 * 2
        calls_per_month = 250 * 2
        self.assertGreater(COLLECT_EMPTY_MONTH_MIN_CALLS, measured_zero_calls)
        self.assertLess(COLLECT_EMPTY_MONTH_MIN_CALLS, calls_per_month)


class FakeConn:
    """execute 된 SQL 과 commit 횟수를 기록한다."""

    def __init__(self):
        self.executed = []
        self.commits = 0

    def cursor(self):
        conn = self

        class _Cursor:
            def execute(self, sql, params=None):
                conn.executed.append(sql)

            def fetchone(self):
                return (1,)

        return _Cursor()

    def commit(self):
        self.commits += 1

    def close(self):
        pass


class TestCollectionMonths(unittest.TestCase):
    """지난달 지연 신고분이 월초 이후 수집에서 빠지던 결손 (2026-10-19 실측).

    예전 로직은 'DB 최신 계약월~이번 달'이라 10/1 에 10월 거래 1건이 들어오면 9월 조회가
    멈췄다 — 9월 계약 하순/상순 비율 0.39 (평시 1.0~1.5).
    """

    NOW = datetime(2026, 10, 19, 7, 0)

    def test_월초에_이번달이_있어도_지난달을_포함한다(self):
        self.assertEqual(
            mod.collection_months(202610, self.NOW, 1), ["202610", "202609"]
        )

    def test_최신_월부터_반환한다(self):
        months = mod.collection_months(202610, self.NOW, 2)
        self.assertEqual(months, ["202610", "202609", "202608"])

    def test_연도_경계를_넘는다(self):
        now = datetime(2027, 1, 3)
        self.assertEqual(mod.collection_months(202701, now, 1), ["202701", "202612"])

    def test_오래_멈춘_배치는_공백_월을_따라잡는다(self):
        self.assertEqual(
            mod.collection_months(202606, self.NOW, 1),
            ["202610", "202609", "202608", "202607", "202606"],
        )

    def test_lookback_0_이면_예전처럼_이번달만(self):
        self.assertEqual(mod.collection_months(202610, self.NOW, 0), ["202610"])

    def test_기본_lookback_은_예산_안에_든다(self):
        """1개월 수집 실측 8~10분(518콜) — 대상 월 수 × 10분이 예산 이내여야 한다."""
        from batch.config import COLLECT_LOOKBACK_MONTHS

        self.assertLessEqual((COLLECT_LOOKBACK_MONTHS + 1) * 10, COLLECT_BUDGET_MINUTES)


class TestDbKeepAlive(unittest.TestCase):
    """수집 중 유휴 커넥션 끊김 (2026-10-19 20:33 UTC, SSL SYSCALL EOF → 0건 적재)."""

    def test_첫_시군구_전에_ping_해서_열린_트랜잭션을_닫는다(self):
        conn = FakeConn()
        TestCollectBudget()._run(
            codes=["00001"], budget_seconds=10_000, step=1, conn=conn
        )
        self.assertEqual(conn.executed[0], "SELECT 1")
        self.assertGreaterEqual(conn.commits, 1)

    def test_간격마다_ping_한다(self):
        """step 20초 × 시군구 10곳 = 200초 → 60초 간격이면 첫 ping 포함 4회."""
        conn = FakeConn()
        TestCollectBudget()._run(
            codes=[f"{i:05d}" for i in range(10)],
            budget_seconds=10_000,
            step=20,
            conn=conn,
        )
        self.assertEqual(conn.executed.count("SELECT 1"), 4)

    def test_간격_전에는_ping_하지_않는다(self):
        keepalive = mod.DbKeepAlive(FakeConn(), 60)
        keepalive.ping_if_due(0)
        keepalive.ping_if_due(59)
        self.assertEqual(keepalive.pings, 1)
        keepalive.ping_if_due(60)
        self.assertEqual(keepalive.pings, 2)


class TestApiQueryCodes(unittest.TestCase):
    def test_개편_지역은_API_조회_코드로_부르고_병합_코드는_한_번만(self):
        """인천 개편(2026) 후 API 는 구코드에 0건 — 등록된 조회 코드로 부른다."""
        called = []

        def fake_call(url, code, month, log, **kwargs):
            called.append(code)
            return ok_xml(0)

        with (
            patch.object(
                mod, "get_district_codes", return_value=["11110", "28110", "28140"]
            ),
            patch.object(
                mod,
                "load_api_query_codes",
                return_value={"28110": ["28125", "28155"], "28140": ["28125"]},
            ),
            patch.object(mod, "_get_collection_months", return_value=["202608"]),
            patch.object(mod, "_call_api", fake_call),
            patch.object(mod.time, "sleep"),
        ):
            mod.collect_trades(
                conn=FakeConn(),
                logger=FakeLogger(),
                budget_seconds=3600,
                clock=StepClock(0),
                now=datetime(2026, 8, 17, 3, 0),
            )
        # 매매·전월세 각 1회씩, 회전 오프셋과 무관하게 같은 집합
        self.assertEqual(sorted(set(called)), ["11110", "28125", "28155"])
        self.assertEqual(len(called), 6)


if __name__ == "__main__":
    unittest.main()
