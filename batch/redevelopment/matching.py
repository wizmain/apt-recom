"""정비구역 → 단지(대표 PNU) 연결 — 순수 함수 (DB·파일 I/O 없음).

규칙(2026-11-28 측정: reports/redevelopment/match_feasibility.py, 서울 재건축 166건 중 자동 143건)
  1. 지번: 같은 시군구·법정동·본번의 단지
     - 부번까지 같은 단지가 있으면 그 단지들(jibun_exact, 한 구역에 여러 단지 가능)
     - 본번만 같은 단지가 하나뿐이면 그 단지(jibun_main). 둘 이상이면 이름으로 넘어간다
       (예: 잠원동 65-33 신반포22차 — 본번 65 에 신반포7차·메이플라워 등이 함께 있다)
  2. 이름: 정규화한 이름이 **정확히 같은** 대표 단지가 하나뿐일 때(name). 부분 일치는 오연결 위험이 커
     자동 연결하지 않는다(예: "권선1구역(동남아파트)" → 평동동남·화서동남).
     이름이 같아도 위치 단서가 맞지 않으면 연결하지 않는다 — 같은 시군구의 동명 단지가 흔하다
     (실측 오연결: 개봉동 길훈아파트 → 오류동 길훈, 평내1(진주아파트) → 오남리 진주아파트).
       - 서울: 구역 지번의 법정동과 단지 주소 법정동이 같은 계열(앞부분 일치, 망우본동 ~ 망우동)
       - 국토부: 구역명 앞 지명("평내1(…)" 의 평내)이 단지 주소에 포함
       - 단서가 없으면(구역명이 단지명뿐) 이름만으로 판단
  연결하지 못한 구역은 사유·후보와 함께 검토 목록으로 보낸다.

단지는 그룹 구성원 주소까지 보고, 연결은 대표 단지(group_pnu)로 한다 — 가격흐름·상세가 대표 단지 기준이다.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from typing import NamedTuple

METHOD_JIBUN_EXACT = "jibun_exact"
METHOD_JIBUN_MAIN = "jibun_main"
METHOD_NAME = "name"
METHOD_MANUAL = "manual"  # 사람이 넣은 연결 — 재적재해도 유지

REASON_JIBUN_AMBIGUOUS = "jibun_ambiguous"
REASON_NAME_AMBIGUOUS = "name_ambiguous"
REASON_NAME_LOCATION_MISMATCH = "name_location_mismatch"
REASON_NO_MATCH = "no_match"

MIN_NAME_KEY_LENGTH = 2

# "이촌동300-23", "양천구신정동311", "중곡4동18-24", "목동925번지일대" 같은 위치 표기
_ADDRESS_NOISE_RE = re.compile(r"번지|일대|외\s*\d+\s*필지")
# 앞에 붙은 구 이름("양천구신정동311")만 뗀다. "구" 앞에 한 글자 이상을 요구해야 "구로동23" 의
# 첫 글자 "구"를 구 이름으로 잘못 떼지 않는다.
_GU_PREFIX_RE = re.compile(r"^[가-힣]+?구(?=[가-힣]+?(?:동|가)\s*\d)")
# 법정동 뒤 "N가"(당산동4가, 종로1가)는 법정동 이름의 일부다 — 먼저 시도하지 않으면 "당산동4가91" 을
# 당산동 4번지로 읽어 당산동4가 단지 전부가 한 구역에 붙는다(2026-11-28 실측).
_JIBUN_RE = re.compile(r"(\S+?(?:동\d+가|\d+가|동|가|리))\s*(?:산\s*)?(\d+)(?:-(\d+))?")
_ADMIN_DONG_RE = re.compile(r"^(\D+?)\d+동$")  # 행정동 "중곡4동" → 법정동 "중곡동"
_NAME_NOISE_RE = re.compile(
    r"아파트|APT|재건축|정비사업|정비구역|[\s\-_.·,()（）]", re.IGNORECASE
)
_PAREN_RE = re.compile(r"[(（](.+?)[)）]")
_NAME_SPLIT_RE = re.compile(r"[,·]")
_DONG_SUFFIX_RE = re.compile(r"\d*(?:동|가|리)$")
# 구역명 앞 지명: "평내1(진주아파트)", "영통3구역(원천주공)", "부곡다구역(우성5차아파트)"
_ZONE_PLACE_RE = re.compile(r"^([가-힣]{2,}?)\d*(?:구역)?[(（]")


class Jibun(NamedTuple):
    dong: str
    main: int
    sub: int


class ApartmentRef(NamedTuple):
    pnu: str
    group_pnu: str
    sigungu_code: str
    plat_plc: str | None
    name: str | None


class ApartmentIndex(NamedTuple):
    by_jibun: dict[tuple[str, str, int], list[tuple[int, str]]]  # → [(부번, 대표 PNU)]
    by_name: dict[tuple[str, str], set[str]]  # (시군구, 정규화 이름) → {대표 PNU}
    addresses: dict[
        str, list[str]
    ]  # 대표 PNU → 그룹 구성원 지번 주소들 (위치 단서 확인용)


class MatchResult(NamedTuple):
    pnus: tuple[str, ...]  # 연결할 대표 PNU (없으면 빈 튜플)
    method: str | None
    review_reason: str | None
    candidates: tuple[str, ...]  # 검토용 후보 대표 PNU


def parse_jibun(text: str | None) -> Jibun | None:
    """위치 표기에서 (법정동, 본번, 부번). 앞에 붙은 구 이름·번지·일대는 무시한다."""
    if not text:
        return None
    cleaned = _ADDRESS_NOISE_RE.sub("", str(text))
    cleaned = _GU_PREFIX_RE.sub("", cleaned.strip())
    match = _JIBUN_RE.search(cleaned)
    if not match:
        return None
    dong = _ADMIN_DONG_RE.sub(lambda m: f"{m.group(1)}동", match.group(1))
    return Jibun(dong, int(match.group(2)), int(match.group(3) or 0))


def dong_stem(dong: str) -> str:
    """법정·행정동 표기의 비교용 어간: 망우본동 → 망우본, 중곡4동 → 중곡, 종로1가 → 종로."""
    return _DONG_SUFFIX_RE.sub("", dong)


class LocationHint(NamedTuple):
    dong_stem: str | None  # 서울: 구역 지번의 법정동 어간
    place: str | None  # 국토부: 구역명 앞 지명


def location_hint(jibun_address: str | None, zone_name: str) -> LocationHint:
    jibun = parse_jibun(jibun_address)
    if jibun is not None:
        return LocationHint(dong_stem(jibun.dong), None)
    match = _ZONE_PLACE_RE.match(zone_name or "")
    return LocationHint(None, match.group(1) if match else None)


def _near(hint: LocationHint, addresses: list[str]) -> bool:
    """단지 주소들 중 하나라도 위치 단서와 맞는지. 단서가 없으면 항상 참."""
    if hint.dong_stem:
        for address in addresses:
            jibun = parse_jibun(address)
            if jibun is None:
                continue
            stem = dong_stem(jibun.dong)
            if stem.startswith(hint.dong_stem) or hint.dong_stem.startswith(stem):
                return True
        return False
    if hint.place:
        return any(hint.place in address for address in addresses)
    return True


def normalize_name(text: str | None) -> str:
    return _NAME_NOISE_RE.sub("", text or "")


def zone_name_keys(zone_name: str) -> list[str]:
    """구역명 → 이름 비교 키. 괄호 안(대개 단지명, "금곡2(서울아파트)")이 있으면 그것을 쓰고,
    쉼표·가운뎃점으로 나뉜 여러 단지("철산주공8,9단지")는 각각 키로 만든다."""
    inner = _PAREN_RE.findall(zone_name or "")
    parts = inner if inner else [_PAREN_RE.sub("", zone_name or "")]
    keys: list[str] = []
    for part in parts:
        for piece in _NAME_SPLIT_RE.split(part):
            key = normalize_name(piece)
            if len(key) >= MIN_NAME_KEY_LENGTH and key not in keys:
                keys.append(key)
    return keys


def build_index(apartments: Iterable[ApartmentRef]) -> ApartmentIndex:
    by_jibun: dict[tuple[str, str, int], list[tuple[int, str]]] = defaultdict(list)
    by_name: dict[tuple[str, str], set[str]] = defaultdict(set)
    addresses: dict[str, list[str]] = defaultdict(list)
    for apt in apartments:
        if apt.plat_plc:
            addresses[apt.group_pnu].append(apt.plat_plc)
        jibun = parse_jibun(apt.plat_plc)
        if jibun is not None:
            by_jibun[(apt.sigungu_code, jibun.dong, jibun.main)].append(
                (jibun.sub, apt.group_pnu)
            )
        name = normalize_name(apt.name)
        if len(name) >= MIN_NAME_KEY_LENGTH:
            by_name[(apt.sigungu_code, name)].add(apt.group_pnu)
    return ApartmentIndex(dict(by_jibun), dict(by_name), dict(addresses))


def _by_name(sigungu_code: str, zone_name: str, index: ApartmentIndex) -> set[str]:
    hits: set[str] = set()
    for key in zone_name_keys(zone_name):
        hits |= index.by_name.get((sigungu_code, key), set())
    return hits


def match_zone(
    sigungu_code: str,
    jibun_address: str | None,
    zone_name: str,
    index: ApartmentIndex,
) -> MatchResult:
    jibun_candidates: set[str] = set()
    jibun = parse_jibun(jibun_address)
    if jibun is not None:
        entries = index.by_jibun.get((sigungu_code, jibun.dong, jibun.main), [])
        exact = {pnu for sub, pnu in entries if sub == jibun.sub}
        if exact:
            return MatchResult(tuple(sorted(exact)), METHOD_JIBUN_EXACT, None, ())
        jibun_candidates = {pnu for _sub, pnu in entries}
        if len(jibun_candidates) == 1:
            return MatchResult(tuple(jibun_candidates), METHOD_JIBUN_MAIN, None, ())

    name_hits = _by_name(sigungu_code, zone_name, index)
    hint = location_hint(jibun_address, zone_name)
    near_hits = {p for p in name_hits if _near(hint, index.addresses.get(p, []))}
    if len(near_hits) == 1:
        return MatchResult(tuple(near_hits), METHOD_NAME, None, ())
    if near_hits:
        return MatchResult((), None, REASON_NAME_AMBIGUOUS, tuple(sorted(near_hits)))
    if name_hits:
        return MatchResult(
            (), None, REASON_NAME_LOCATION_MISMATCH, tuple(sorted(name_hits))
        )
    if jibun_candidates:
        return MatchResult(
            (), None, REASON_JIBUN_AMBIGUOUS, tuple(sorted(jibun_candidates))
        )
    return MatchResult((), None, REASON_NO_MATCH, ())
