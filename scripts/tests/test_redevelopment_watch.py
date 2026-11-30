"""batch.redevelopment.watch_sources 순수 함수 검증 — DB·네트워크 없이 (CI 대상).

예시 문자열은 2026-11-29 실제 페이지(서울 OA-22856 HTML, data.go.kr 15160169 카탈로그 JSON) 형식이다.
"""

import json
import unittest
from datetime import date

from batch.redevelopment.watch_sources import (
    STATUS_CURRENT,
    STATUS_FAILED,
    STATUS_NEW,
    build_slack_payload,
    extract_molit_base_date,
    extract_seoul_base_date,
    judge,
    needs_notice,
)

SEOUL_HTML = """
<a href="javascript:downloadFile('2')">★(26년 6월기준) 서울시 정비사업 추진현황.xlsx</a>
<a href="javascript:downloadFile('1')">★(26년 3월기준) 서울시 정비사업 추진현황.xlsx</a>
"""
MOLIT_JSON = json.dumps(
    {
        "name": "국토교통부_전국 도시정비사업 통합 데이터",
        "alternateName": "국토교통부_전국 도시정비사업 통합 데이터_20260518",
        "dateModified": "2026-07-02",
    },
    ensure_ascii=False,
)
DOWNLOAD_URLS = {
    "seoul_oa22856": "https://seoul.example",
    "molit_15160169": "https://molit.example",
}


class TestExtract(unittest.TestCase):
    def test_서울_가장_최근_기준월의_말일(self):
        self.assertEqual(extract_seoul_base_date(SEOUL_HTML), date(2026, 6, 30))
        later = SEOUL_HTML + "★(26년 9월기준) 서울시 정비사업 추진현황.xlsx"
        self.assertEqual(extract_seoul_base_date(later), date(2026, 9, 30))
        self.assertEqual(extract_seoul_base_date("(27년 2월 기준)"), date(2027, 2, 28))

    def test_서울_표기가_없으면_None(self):
        self.assertIsNone(extract_seoul_base_date("<html>개편된 페이지</html>"))
        self.assertIsNone(extract_seoul_base_date("(26년 13월기준)"))

    def test_국토부_alternateName_날짜(self):
        self.assertEqual(extract_molit_base_date(MOLIT_JSON), date(2026, 5, 18))

    def test_국토부_형식이_다르면_None(self):
        self.assertIsNone(extract_molit_base_date("<html>오류</html>"))
        self.assertIsNone(
            extract_molit_base_date(json.dumps({"alternateName": "이름만"}))
        )
        self.assertIsNone(extract_molit_base_date(json.dumps([1, 2])))


class TestJudge(unittest.TestCase):
    def test_게시가_적재보다_새로우면_새_버전(self):
        r = judge("seoul_oa22856", "서울", SEOUL_HTML, None, date(2026, 3, 31))
        self.assertEqual((r.status, r.page_base_date), (STATUS_NEW, date(2026, 6, 30)))

    def test_같으면_최신(self):
        r = judge("molit_15160169", "국토부", MOLIT_JSON, None, date(2026, 5, 18))
        self.assertEqual(r.status, STATUS_CURRENT)

    def test_적재_전이면_새_버전(self):
        r = judge("molit_15160169", "국토부", MOLIT_JSON, None, None)
        self.assertEqual(r.status, STATUS_NEW)

    def test_조회_오류나_표기_없음은_실패(self):
        fetch_failed = judge(
            "seoul_oa22856", "서울", None, "페이지 조회 실패: Timeout", None
        )
        self.assertEqual(fetch_failed.status, STATUS_FAILED)
        unparsable = judge(
            "seoul_oa22856", "서울", "<html></html>", None, date(2026, 6, 30)
        )
        self.assertEqual(unparsable.status, STATUS_FAILED)


class TestSlackPayload(unittest.TestCase):
    def test_새_버전은_받을_곳과_적재_명령(self):
        results = [
            judge("seoul_oa22856", "서울", SEOUL_HTML, None, date(2026, 3, 31)),
            judge("molit_15160169", "국토부", MOLIT_JSON, None, date(2026, 5, 18)),
        ]
        text = build_slack_payload(results, DOWNLOAD_URLS)["text"]
        self.assertIn("https://seoul.example", text)
        self.assertIn("--source seoul_oa22856", text)
        self.assertIn("--base-date 2026-06-30", text)
        self.assertNotIn("--source molit_15160169", text)  # 최신인 출처는 명령 없음
        self.assertTrue(needs_notice(results))

    def test_모두_최신이면_알림_불필요(self):
        results = [
            judge("molit_15160169", "국토부", MOLIT_JSON, None, date(2026, 5, 18))
        ]
        self.assertFalse(needs_notice(results))

    def test_실패는_사유와_확인_주소(self):
        results = [judge("seoul_oa22856", "서울", "<html></html>", None, None)]
        text = build_slack_payload(results, DOWNLOAD_URLS)["text"]
        self.assertIn("감지 실패", text)
        self.assertIn("https://seoul.example", text)
        self.assertTrue(needs_notice(results))


if __name__ == "__main__":
    unittest.main()
