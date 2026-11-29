"""batch.redevelopment 순수 함수 검증 — DB·네트워크·파일 없이 (CI 대상).

지번·이름 사례는 2026-11-28 실제 원본(서울 OA-22856 26.6월말, 국토부 15160169 20260518)에서 잡은 것이다.
"""

import unittest
from datetime import date, datetime

from batch.redevelopment.codes import (
    UnknownCodeError,
    build_alias_index,
    build_sigungu_index,
    parse_scope,
    resolve_all,
    resolve_sigungu,
)
from batch.redevelopment.matching import (
    METHOD_JIBUN_EXACT,
    METHOD_JIBUN_MAIN,
    METHOD_NAME,
    REASON_JIBUN_AMBIGUOUS,
    REASON_NAME_LOCATION_MISMATCH,
    REASON_NO_MATCH,
    ApartmentRef,
    Jibun,
    build_index,
    match_zone,
    parse_jibun,
    zone_name_keys,
)
from batch.redevelopment.sources import (
    MOLIT_HEADER,
    SEOUL_HEADER_CHECKS,
    SourceFormatError,
    dedupe_records,
    parse_molit_rows,
    parse_seoul_rows,
)

SEOUL_WIDTH = 42


def seoul_header() -> list[tuple]:
    rows = [[None] * SEOUL_WIDTH for _ in range(4)]
    for row_index, col, text in SEOUL_HEADER_CHECKS:
        rows[row_index][col] = text
    return [tuple(r) for r in rows]


def seoul_row(cells: dict | None = None) -> tuple:
    row = [None] * SEOUL_WIDTH
    defaults = {
        0: 1460,
        2: "용산구",
        3: "한강맨션아파트",
        4: "이촌동300-23",
        5: "이촌로248",
        8: "아파트지구재건축",
        9: "관리처분",
        10: 660,
        23: 1441,
    }
    for col, value in {**defaults, **(cells or {})}.items():
        row[col] = value
    return tuple(row)


def apt(pnu, sgg, plat, name, group=None):
    return ApartmentRef(pnu, group or pnu, sgg, plat, name)


class TestCodes(unittest.TestCase):
    ROWS = [
        {"code": "association", "extra": "조합설립|4)조합설립인가|17)사업시행자지정"},
        {"code": "construction", "extra": "착공|7)착공"},
    ]

    def test_별칭을_코드로_접는다(self):
        index = build_alias_index(self.ROWS)
        self.assertEqual(index["4)조합설립인가"], "association")
        self.assertEqual(index["착공"], "construction")

    def test_별칭이_두_코드에_걸리면_설정오류(self):
        with self.assertRaises(ValueError):
            build_alias_index(self.ROWS + [{"code": "other", "extra": "착공"}])

    def test_모르는_표기는_모아서_중단(self):
        index = build_alias_index(self.ROWS)
        with self.assertRaises(UnknownCodeError) as ctx:
            resolve_all(["착공", "준공", "이주"], index, "단계")
        self.assertIn("준공", str(ctx.exception))
        self.assertIn("이주", str(ctx.exception))

    def test_범위(self):
        self.assertEqual(parse_scope("28, 41"), ["28", "41"])
        self.assertEqual(parse_scope(""), [])

    def test_시군구_이름_색인(self):
        index = build_sigungu_index(
            [
                {"code": "41113", "name": "권선구", "extra": "수원"},
                {"code": "41595", "name": "병점구", "extra": "경기 화성시"},
                {"code": "41360", "name": "남양주시", "extra": "경기"},
                {"code": "28110", "name": "중구", "extra": "인천"},
                {"code": "11140", "name": "중구", "extra": "서울"},
            ]
        )
        self.assertEqual(resolve_sigungu("41", "수원권선구", index), "41113")
        self.assertEqual(resolve_sigungu("41", "화성병점구", index), "41595")
        self.assertEqual(resolve_sigungu("41", "남양주시", index), "41360")
        # 같은 이름은 시도로 갈린다
        self.assertEqual(resolve_sigungu("28", "중구", index), "28110")
        self.assertEqual(resolve_sigungu("11", "중구", index), "11140")
        self.assertIsNone(resolve_sigungu("41", "화성효행구", index))


class TestSeoulSource(unittest.TestCase):
    def test_행_파싱_최초_인가일과_빈값(self):
        rows = seoul_header() + [
            seoul_row({11: datetime(2017, 6, 22), 14: datetime(2019, 3, 1), 20: "-"}),
            seoul_row({0: None}),  # 합계·빈 줄
        ]
        (record,) = parse_seoul_rows(rows)
        self.assertEqual(record.source_zone_key, "1460")
        self.assertEqual(record.sido_name, "서울특별시")
        self.assertEqual(record.zone_designated_on, date(2017, 6, 22))
        self.assertEqual(record.association_approved_on, date(2019, 3, 1))
        self.assertIsNone(record.relocation_started_on)
        self.assertEqual(
            (record.count_existing_households, record.count_planned_households),
            (660, 1441),
        )

    def test_헤더가_바뀌면_중단(self):
        header = [list(r) for r in seoul_header()]
        header[2][14] = "사업시행인가"  # 칸이 밀린 경우
        with self.assertRaises(SourceFormatError):
            parse_seoul_rows([tuple(r) for r in header] + [seoul_row()])

    def test_날짜칸에_예상밖_값이면_중단(self):
        with self.assertRaises(SourceFormatError):
            parse_seoul_rows(seoul_header() + [seoul_row({14: "2019년"})])


class TestMolitSource(unittest.TestCase):
    def test_키_세대수_해당없음(self):
        rows = [
            MOLIT_HEADER,
            [
                "경기도",
                "수원영통구",
                "영통3구역(원천주공)",
                "3)추진위구성",
                "3)재건축(공동주택)",
                "1)조합",
                "1,333 ",
            ],
            [
                "인천광역시",
                "남동구",
                "구월",
                "7)착공",
                "2)재개발(도시정비)",
                "1)조합",
                "해당없음",
            ],
        ]
        first, second = parse_molit_rows(rows)
        self.assertEqual(
            first.source_zone_key,
            "경기도|수원영통구|영통3구역(원천주공)|3)재건축(공동주택)",
        )
        self.assertEqual(first.count_planned_households, 1333)
        self.assertIsNone(first.jibun_address)
        self.assertIsNone(second.count_planned_households)

    def test_헤더가_다르면_중단(self):
        with self.assertRaises(SourceFormatError):
            parse_molit_rows([["시도", "시군구"], ["경기도", "수원시"]])

    def test_완전히_같은_행만_중복_제거(self):
        row = [
            "인천광역시",
            "남동구",
            "남촌동",
            "2)정비구역지정",
            "5)주거환경개선",
            "1)조합",
            "0",
        ]
        records = parse_molit_rows([MOLIT_HEADER, row, row])
        kept, dropped = dedupe_records(records)
        self.assertEqual((len(kept), dropped), (1, 1))
        different = parse_molit_rows(
            [MOLIT_HEADER, row, row[:3] + ["7)착공"] + row[4:]]
        )
        with self.assertRaises(SourceFormatError):
            dedupe_records(different)


class TestParseJibun(unittest.TestCase):
    def test_실측_표기(self):
        cases = {
            "이촌동300-23": Jibun("이촌동", 300, 23),
            "양천구신정동311": Jibun("신정동", 311, 0),  # 앞에 붙은 구 이름
            "구로동23": Jibun("구로동", 23, 0),  # 동 이름 첫 글자 "구"는 떼지 않는다
            "중곡4동18-24": Jibun("중곡동", 18, 24),  # 행정동 → 법정동
            "목동925번지일대": Jibun("목동", 925, 0),
            "당산동4가91": Jibun("당산동4가", 91, 0),  # "N가"는 법정동 이름의 일부
            "서울특별시 영등포구 당산동4가 29번지": Jibun("당산동4가", 29, 0),
            "서울 강남구 대치동 500": Jibun("대치동", 500, 0),
        }
        for text, expected in cases.items():
            self.assertEqual(parse_jibun(text), expected, text)
        self.assertIsNone(parse_jibun(None))
        self.assertIsNone(parse_jibun("이촌로248"))


class TestZoneNameKeys(unittest.TestCase):
    def test_괄호안_단지명_우선_여러_단지_분리(self):
        self.assertEqual(zone_name_keys("금곡2(서울아파트)"), ["서울"])
        self.assertEqual(
            zone_name_keys("영통2구역(매탄주공4,5단지)"), ["매탄주공4", "5단지"]
        )
        self.assertEqual(zone_name_keys("방학신동아1단지아파트"), ["방학신동아1단지"])


class TestMatchZone(unittest.TestCase):
    INDEX = build_index(
        [
            apt("P1", "11170", "서울특별시 용산구 이촌동 300-23번지", "한강맨션"),
            apt(
                "P1M",
                "11170",
                "서울특별시 용산구 이촌동 300-24번지",
                "한강맨션2",
                group="P1",
            ),
            apt("P2", "11650", "서울특별시 서초구 잠원동 65-1번지", "신반포7차"),
            apt("P3", "11650", "서울특별시 서초구 잠원동 65-7번지", "메이플라워"),
            apt("P4", "11560", "서울특별시 영등포구 여의도동 54번지", "여의도진주"),
            apt("P5", "11530", "서울특별시 구로구 오류동 150-42번지", "길훈"),
            apt("P6", "11260", "서울특별시 중랑구 망우동 178-80번지", "염광아파트"),
            apt(
                "P7", "41360", "경기도 남양주시 오남읍 오남리 683-30번지", "진주아파트"
            ),
            apt("P8", "41360", "경기도 남양주시 금곡동 159-59번지", "서울아파트"),
        ]
    )

    def test_지번_정확일치는_대표_단지로(self):
        result = match_zone("11170", "이촌동300-24", "한강맨션아파트", self.INDEX)
        self.assertEqual((result.pnus, result.method), (("P1",), METHOD_JIBUN_EXACT))

    def test_본번만_같은_단지가_하나면_연결(self):
        result = match_zone("11560", "여의도동54-4", "여의도진주아파트", self.INDEX)
        self.assertEqual((result.pnus, result.method), (("P4",), METHOD_JIBUN_MAIN))

    def test_본번만_같은_단지가_여럿이면_검토(self):
        result = match_zone("11650", "잠원동65-33", "신반포22차", self.INDEX)
        self.assertEqual(result.pnus, ())
        self.assertEqual(result.review_reason, REASON_JIBUN_AMBIGUOUS)
        self.assertEqual(result.candidates, ("P2", "P3"))

    def test_이름이_같아도_동이_다르면_검토(self):
        result = match_zone("11530", "개봉동312-38", "길훈아파트", self.INDEX)
        self.assertEqual(result.review_reason, REASON_NAME_LOCATION_MISMATCH)
        self.assertEqual(result.candidates, ("P5",))

    def test_같은_계열_동이면_이름으로_연결(self):
        result = match_zone("11260", "망우본동178-1", "망우1(염광아파트)", self.INDEX)
        self.assertEqual((result.pnus, result.method), (("P6",), METHOD_NAME))

    def test_국토부_구역명_지명이_주소에_없으면_검토(self):
        result = match_zone("41360", None, "평내1(진주아파트)", self.INDEX)
        self.assertEqual(result.review_reason, REASON_NAME_LOCATION_MISMATCH)
        ok = match_zone("41360", None, "금곡2(서울아파트)", self.INDEX)
        self.assertEqual((ok.pnus, ok.method), (("P8",), METHOD_NAME))

    def test_부분_일치는_연결하지_않는다(self):
        result = match_zone("11650", None, "신반포", self.INDEX)
        self.assertEqual(result.review_reason, REASON_NO_MATCH)


if __name__ == "__main__":
    unittest.main()
