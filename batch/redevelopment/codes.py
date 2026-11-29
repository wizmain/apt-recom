"""정비사업 코드값 해석 — 순수 함수 (DB·파일 I/O 없음).

출처마다 단계·사업유형 표기가 달라("조합설립" / "4)조합설립인가") common_code 의 extra 별칭으로
코드에 접는다. 시군구는 원본이 이름만 주므로 common_code sigungu 로 이름 색인을 만든다.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping

ALIAS_SEPARATOR = "|"
SCOPE_SEPARATOR = ","


class UnknownCodeError(ValueError):
    """별칭에 없는 원본 표기 — common_code 에 별칭을 추가해야 한다."""


def build_alias_index(rows: Iterable[Mapping]) -> dict[str, str]:
    """common_code 행({code, extra}) → {원본 표기: 코드}. 한 표기가 두 코드에 걸리면 설정 오류."""
    index: dict[str, str] = {}
    for row in rows:
        for alias in (row["extra"] or "").split(ALIAS_SEPARATOR):
            alias = alias.strip()
            if not alias:
                continue
            if alias in index and index[alias] != row["code"]:
                raise ValueError(
                    f"별칭 '{alias}' 이 {index[alias]}·{row['code']} 에 중복"
                )
            index[alias] = row["code"]
    return index


def resolve_all(raw_values: Iterable[str], index: Mapping[str, str], kind: str) -> None:
    """원본 표기가 모두 별칭에 있는지 검사. 없으면 모은 표기와 함께 UnknownCodeError."""
    unknown = sorted({v for v in raw_values if v not in index})
    if unknown:
        raise UnknownCodeError(
            f"{kind} 별칭 없음: {unknown} — common_code 별칭(extra) 추가 필요"
        )


def parse_scope(extra: str) -> list[str]:
    """redevelopment_source.extra "28,41" → 시도 코드 목록."""
    return [
        code.strip() for code in (extra or "").split(SCOPE_SEPARATOR) if code.strip()
    ]


def build_sigungu_index(rows: Iterable[Mapping]) -> dict[tuple[str, str], set[str]]:
    """common_code sigungu 행({code, name, extra}) → {(시도코드, 표기): {시군구코드}}.

    원본 표기 형식: 서울은 "용산구", 국토부는 "수원권선구"(시+구 붙여 씀)·"남양주시"·"중구".
    extra 는 상위 시 표기("수원", "경기 화성시")라 마지막 토큰에서 "시"를 뗀 이름을 구 앞에 붙인다.
    """
    index: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        code, name = row["code"], row["name"]
        sido = code[:2]
        index[(sido, name)].add(code)
        extra_tokens = (row["extra"] or "").split()
        if not extra_tokens:
            continue
        city = extra_tokens[-1].removesuffix("시")
        if city and city != name.removesuffix("시"):
            index[(sido, f"{city}{name}")].add(code)
            index[(sido, f"{city}시 {name}")].add(code)
    return dict(index)


def resolve_sigungu(
    sido_code: str, name: str, index: Mapping[tuple[str, str], set[str]]
) -> str | None:
    """시도 안에서 표기가 가리키는 시군구 코드. 없거나 둘 이상이면 None(호출자가 보고)."""
    codes = index.get((sido_code, name.strip()), set())
    return next(iter(codes)) if len(codes) == 1 else None
