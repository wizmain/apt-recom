"""정비사업 원본 파일 → 공통 구역 행(ZoneRecord). 파일을 읽기만 하고 DB 는 쓰지 않는다.

  서울 OA-22856  xlsx, 4행 병합 헤더 + 데이터. 주소·단계별 일자 있음(분기 갱신)
  국토부 15160169 csv(cp949), 7칸. 시도·시군구·구역명·현 단계만(연간 갱신)

원본 형식이 바뀌면 칸 위치가 어긋나 잘못된 값이 조용히 들어가므로, 헤더 표기를 검사해 다르면 멈춘다.
"""

from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple

EMPTY_MARKERS = {"", "-", "해당없음"}  # 국토부 세대수 칸의 "해당없음"(재개발 일부)


class ZoneRecord(NamedTuple):
    source_zone_key: str
    sido_name: str  # 원본 시도 표기 (서울 출처는 고정값)
    sigungu_name: str
    zone_name: str
    business_type_raw: str
    stage_raw: str
    jibun_address: str | None
    road_address: str | None
    zone_designated_on: date | None
    committee_on: date | None
    association_approved_on: date | None
    building_review_on: date | None
    project_approved_on: date | None
    management_disposal_on: date | None
    relocation_started_on: date | None
    construction_started_on: date | None
    count_existing_households: int | None
    count_planned_households: int | None


class SourceFormatError(ValueError):
    """원본 헤더가 예상과 다르다 — 칸 위치를 다시 확인해야 한다."""


# ── 서울 OA-22856 ────────────────────────────────────────────────────

SEOUL_SIDO_NAME = "서울특별시"
SEOUL_HEADER_ROWS = 4
# (헤더 행 번호 0-base, 칸 번호, 기대 표기의 앞부분) — 2026.6월말 기준 파일에서 확인
SEOUL_HEADER_CHECKS = (
    (0, 0, "CODE"),
    (0, 2, "자치구"),
    (0, 3, "구역명"),
    (0, 9, "사업추진단계"),
    (0, 10, "기존 가구수"),
    (2, 11, "구역지정"),
    (2, 13, "추진위원회"),
    (2, 14, "조합설립인가"),
    (2, 15, "건축심의"),
    (2, 16, "사업시행인가"),
    (2, 18, "관리처분"),
    (2, 22, "착공"),
    (3, 4, "위치1(지번주소)"),
    (3, 5, "위치2(도로명주소)"),
    (3, 8, "사업유형"),
    (3, 11, "최초"),
    (3, 20, "이주시작일"),
    (1, 23, "총합계"),
)
# 데이터 칸 위치 — 단계별 일자는 "최초" 칸을 쓴다(변경 인가일은 최초 진입 시점이 아니다).
_COL_CODE, _COL_GU, _COL_NAME, _COL_JIBUN, _COL_ROAD = 0, 2, 3, 4, 5
_COL_TYPE, _COL_STAGE, _COL_EXISTING = 8, 9, 10
_COL_DESIGNATED, _COL_COMMITTEE, _COL_ASSOCIATION, _COL_REVIEW = 11, 13, 14, 15
_COL_PROJECT, _COL_DISPOSAL, _COL_RELOCATION, _COL_CONSTRUCTION = 16, 18, 20, 22
_COL_PLANNED = 23


def _to_date(value) -> date | None:
    if value is None or (isinstance(value, str) and value.strip() in EMPTY_MARKERS):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise SourceFormatError(f"날짜 칸에 예상 밖 값: {value!r}")


def _to_int(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).replace(",", "").strip()
    if text in EMPTY_MARKERS:
        return None
    return int(float(text))


def _to_text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def check_seoul_header(header_rows: list[tuple]) -> None:
    for row_index, col, expected in SEOUL_HEADER_CHECKS:
        actual = str(header_rows[row_index][col] or "").replace("\n", "")
        if not actual.startswith(expected):
            raise SourceFormatError(
                f"서울 헤더 {row_index + 1}행 {col + 1}열: 기대 '{expected}', 실제 '{actual}'"
            )


def seoul_record(row: tuple) -> ZoneRecord:
    return ZoneRecord(
        source_zone_key=str(row[_COL_CODE]),
        sido_name=SEOUL_SIDO_NAME,
        sigungu_name=_to_text(row[_COL_GU]) or "",
        zone_name=_to_text(row[_COL_NAME]) or "",
        business_type_raw=_to_text(row[_COL_TYPE]) or "",
        stage_raw=_to_text(row[_COL_STAGE]) or "",
        jibun_address=_to_text(row[_COL_JIBUN]),
        road_address=_to_text(row[_COL_ROAD]),
        zone_designated_on=_to_date(row[_COL_DESIGNATED]),
        committee_on=_to_date(row[_COL_COMMITTEE]),
        association_approved_on=_to_date(row[_COL_ASSOCIATION]),
        building_review_on=_to_date(row[_COL_REVIEW]),
        project_approved_on=_to_date(row[_COL_PROJECT]),
        management_disposal_on=_to_date(row[_COL_DISPOSAL]),
        relocation_started_on=_to_date(row[_COL_RELOCATION]),
        construction_started_on=_to_date(row[_COL_CONSTRUCTION]),
        count_existing_households=_to_int(row[_COL_EXISTING]),
        count_planned_households=_to_int(row[_COL_PLANNED]),
    )


def parse_seoul_rows(rows: list[tuple]) -> list[ZoneRecord]:
    """첫 시트 전체 행(헤더 포함) → 구역 행. CODE 가 빈 행(합계·빈 줄)은 건너뛴다."""
    check_seoul_header(rows[:SEOUL_HEADER_ROWS])
    return [
        seoul_record(row)
        for row in rows[SEOUL_HEADER_ROWS:]
        if row and row[_COL_CODE] is not None
    ]


def parse_seoul_xlsx(path: Path) -> list[ZoneRecord]:
    import openpyxl

    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        rows = list(workbook.worksheets[0].iter_rows(values_only=True))
    finally:
        workbook.close()
    return parse_seoul_rows(rows)


# ── 국토부 15160169 ──────────────────────────────────────────────────

MOLIT_HEADER = [
    "시도",
    "시군구",
    "구역명칭",
    "현 사업추진단계",
    "사업유형",
    "사업시행자",
    "공급 예정 세대수",
]
MOLIT_ENCODINGS = ("utf-8-sig", "cp949")
_KEY_SEPARATOR = "|"


def molit_record(row: list[str]) -> ZoneRecord:
    sido, sigungu, zone_name, stage, business_type, _operator, planned = (
        cell.strip() for cell in row
    )
    return ZoneRecord(
        # 원본에 구역 식별자가 없어 표기 조합을 키로 쓴다(사업유형까지 넣어야 시군구 내 동명 구역이 갈린다).
        source_zone_key=_KEY_SEPARATOR.join((sido, sigungu, zone_name, business_type)),
        sido_name=sido,
        sigungu_name=sigungu,
        zone_name=zone_name,
        business_type_raw=business_type,
        stage_raw=stage,
        jibun_address=None,
        road_address=None,
        zone_designated_on=None,
        committee_on=None,
        association_approved_on=None,
        building_review_on=None,
        project_approved_on=None,
        management_disposal_on=None,
        relocation_started_on=None,
        construction_started_on=None,
        count_existing_households=None,
        count_planned_households=_to_int(planned),
    )


def dedupe_records(records: list[ZoneRecord]) -> tuple[list[ZoneRecord], int]:
    """같은 키의 완전히 같은 행은 하나만 남긴다(원본 중복). 내용이 다른 같은 키는 오류."""
    by_key: dict[str, ZoneRecord] = {}
    duplicates = 0
    for record in records:
        existing = by_key.get(record.source_zone_key)
        if existing is None:
            by_key[record.source_zone_key] = record
        elif existing == record:
            duplicates += 1
        else:
            raise SourceFormatError(
                f"같은 키의 다른 행: {record.source_zone_key} — 키 구성 재검토 필요"
            )
    return list(by_key.values()), duplicates


def parse_molit_rows(rows: list[list[str]]) -> list[ZoneRecord]:
    header = [cell.strip() for cell in rows[0]]
    if header != MOLIT_HEADER:
        raise SourceFormatError(f"국토부 헤더가 다름: {header}")
    return [molit_record(row) for row in rows[1:] if any(cell.strip() for cell in row)]


def parse_molit_csv(path: Path) -> list[ZoneRecord]:
    for encoding in MOLIT_ENCODINGS:
        try:
            with open(path, encoding=encoding, newline="") as handle:
                return parse_molit_rows(list(csv.reader(handle)))
        except UnicodeDecodeError:
            continue
    raise SourceFormatError(f"인코딩 판별 실패 ({', '.join(MOLIT_ENCODINGS)}): {path}")
