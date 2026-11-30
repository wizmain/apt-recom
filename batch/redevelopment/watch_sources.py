"""정비사업 원본 새 버전 감지 → Slack 알림 (ADR-019 부기). 다운로드·적재는 하지 않는다.

출처 페이지에 올라온 최신 기준일과 DB 에 적재된 기준일(redevelopment_zone 출처별 최대 source_base_date)을
비교한다. "마지막으로 본 버전"을 따로 두지 않으므로, 적재하면 알림이 저절로 멈춘다 — 적재 전까지는
실행할 때마다 같은 알림이 다시 간다(미처리 알림).

버전 표기를 읽지 못하거나 페이지를 받지 못하면 "감지 실패"로 알리고 종료 코드 1 — 사이트 개편을
조용히 지나치지 않기 위해서다.

사용법:
  python -m batch.redevelopment.watch_sources              # 결과 출력만
  python -m batch.redevelopment.watch_sources --notify     # 새 버전·실패가 있으면 Slack 알림
  python -m batch.redevelopment.watch_sources --notify --always   # 변화 없어도 요약 전송(연결 시험)
"""

from __future__ import annotations

import argparse
import calendar
import json
import re
import sys
from collections.abc import Callable, Mapping
from datetime import date
from typing import NamedTuple

STATUS_NEW = "new"
STATUS_CURRENT = "current"
STATUS_FAILED = "failed"

SOURCE_GROUP = "redevelopment_source"
YEAR_BASE = 2000  # 서울 파일명의 두 자리 연도("26년")

# 서울 파일명: "★(26년 6월기준) 서울시 정비사업 추진현황.xlsx" — 기준은 그 달 말일
_SEOUL_VERSION_RE = re.compile(r"\(\s*(\d{2})년\s*(\d{1,2})월\s*기준\s*\)")
# 국토부 카탈로그 alternateName: "국토교통부_전국 도시정비사업 통합 데이터_20260518"
_MOLIT_VERSION_RE = re.compile(r"_(\d{4})(\d{2})(\d{2})$")


class WatchResult(NamedTuple):
    source: str
    source_name: str
    status: str
    page_base_date: date | None
    loaded_base_date: date | None
    detail: str  # 실패 사유 등


# ── 버전 추출 (순수 함수) ─────────────────────────────────────────────


def extract_seoul_base_date(html: str) -> date | None:
    """페이지의 파일명 중 가장 최근 "YY년 M월기준" 의 말일. 없으면 None."""
    versions = [
        (YEAR_BASE + int(yy), int(mm)) for yy, mm in _SEOUL_VERSION_RE.findall(html)
    ]
    versions = [(y, m) for y, m in versions if 1 <= m <= 12]
    if not versions:
        return None
    year, month = max(versions)
    return date(year, month, calendar.monthrange(year, month)[1])


def extract_molit_base_date(catalog_json: str) -> date | None:
    """카탈로그 JSON-LD 의 alternateName 끝 _YYYYMMDD. 형식이 다르면 None."""
    try:
        alternate_name = json.loads(catalog_json).get("alternateName") or ""
    except (ValueError, AttributeError):
        return None
    match = _MOLIT_VERSION_RE.search(alternate_name.strip())
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


EXTRACTORS: dict[str, Callable[[str], date | None]] = {
    "seoul_oa22856": extract_seoul_base_date,
    "molit_15160169": extract_molit_base_date,
}


def judge(
    source: str,
    source_name: str,
    page_text: str | None,
    fetch_error: str | None,
    loaded_base_date: date | None,
) -> WatchResult:
    """페이지 본문(또는 조회 오류)과 적재 기준일로 상태를 정한다."""
    if fetch_error is not None:
        return WatchResult(
            source, source_name, STATUS_FAILED, None, loaded_base_date, fetch_error
        )
    page_base_date = EXTRACTORS[source](page_text or "")
    if page_base_date is None:
        return WatchResult(
            source,
            source_name,
            STATUS_FAILED,
            None,
            loaded_base_date,
            "버전 표기를 찾지 못함 — 페이지 형식 변경 가능성",
        )
    if loaded_base_date is None or page_base_date > loaded_base_date:
        return WatchResult(
            source, source_name, STATUS_NEW, page_base_date, loaded_base_date, ""
        )
    return WatchResult(
        source, source_name, STATUS_CURRENT, page_base_date, loaded_base_date, ""
    )


# ── Slack 메시지 (순수 함수) ──────────────────────────────────────────

_STATUS_LABEL = {
    STATUS_NEW: ":new: 새 버전",
    STATUS_FAILED: ":warning: 감지 실패",
    STATUS_CURRENT: ":white_check_mark: 최신",
}


def _load_command(result: WatchResult) -> str:
    return (
        ".venv/bin/python -m batch.redevelopment.load_redevelopment "
        f"--source {result.source} --file <받은 원본> "
        f"--base-date {result.page_base_date.isoformat()} --target local --dry-run"
    )


def build_slack_payload(
    results: list[WatchResult], download_urls: Mapping[str, str]
) -> dict:
    """Incoming Webhook 본문(mrkdwn text). 새 버전은 받을 곳·적재 명령을 함께 싣는다."""
    lines = ["*정비사업 원본 갱신 확인* (ADR-019)"]
    for r in results:
        loaded = r.loaded_base_date.isoformat() if r.loaded_base_date else "없음"
        page = r.page_base_date.isoformat() if r.page_base_date else "?"
        lines.append(
            f"• {_STATUS_LABEL[r.status]} — {r.source_name}: 게시 {page} / 적재 {loaded}"
        )
        if r.status == STATUS_NEW:
            lines.append(f"    받을 곳: {download_urls[r.source]}")
            lines.append(
                f"    적재(로컬 dry-run → --apply, Railway 는 건별 허락): `{_load_command(r)}`"
            )
        elif r.status == STATUS_FAILED:
            lines.append(f"    사유: {r.detail} · 확인: {download_urls[r.source]}")
    return {"text": "\n".join(lines)}


def needs_notice(results: list[WatchResult]) -> bool:
    return any(r.status in (STATUS_NEW, STATUS_FAILED) for r in results)


# ── I/O ──────────────────────────────────────────────────────────────


def _fetch(url: str, timeout: int, user_agent: str) -> tuple[str | None, str | None]:
    import requests

    try:
        response = requests.get(
            url, timeout=timeout, headers={"User-Agent": user_agent}
        )
        response.raise_for_status()
        response.encoding = response.encoding or "utf-8"
        return response.text, None
    except requests.RequestException as error:
        return None, f"페이지 조회 실패: {type(error).__name__} {error}"


def _loaded_state(conn) -> tuple[dict[str, str], dict[str, date]]:
    """(출처 표시명, 출처별 적재 기준일). 출처 목록은 common_code 가 기준이다."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT code, name FROM common_code WHERE group_id = %s ORDER BY sort_order",
            [SOURCE_GROUP],
        )
        names = dict(cur.fetchall())
        cur.execute(
            "SELECT source, MAX(source_base_date) FROM redevelopment_zone GROUP BY source"
        )
        loaded = dict(cur.fetchall())
    return names, loaded


def post_slack(webhook_url: str, payload: dict, timeout: int) -> None:
    import requests

    response = requests.post(webhook_url, json=payload, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(
            f"Slack 전송 실패: HTTP {response.status_code} {response.text[:200]}"
        )


def main() -> int:
    from batch import config
    from batch.db import get_connection

    parser = argparse.ArgumentParser(description="정비사업 원본 새 버전 감지 (ADR-019)")
    parser.add_argument(
        "--notify", action="store_true", help="새 버전·실패가 있으면 Slack 알림"
    )
    parser.add_argument(
        "--always", action="store_true", help="변화 없어도 요약 전송(연결 시험)"
    )
    args = parser.parse_args()

    conn = get_connection()
    try:
        names, loaded = _loaded_state(conn)
    finally:
        conn.close()
    missing = sorted(set(names) - set(config.REDEVELOPMENT_WATCH_SOURCES))
    if missing:
        raise SystemExit(
            f"감시 주소 미설정 출처: {missing} — batch/config.py REDEVELOPMENT_WATCH_SOURCES"
        )

    results = []
    for source, name in names.items():
        text, error = _fetch(
            config.REDEVELOPMENT_WATCH_SOURCES[source]["watch_url"],
            config.REDEVELOPMENT_WATCH_TIMEOUT,
            config.REDEVELOPMENT_WATCH_USER_AGENT,
        )
        results.append(judge(source, name, text, error, loaded.get(source)))

    download_urls = {
        s: v["download_url"] for s, v in config.REDEVELOPMENT_WATCH_SOURCES.items()
    }
    payload = build_slack_payload(results, download_urls)
    print(payload["text"])

    if args.notify and (needs_notice(results) or args.always):
        if not config.SLACK_WEBHOOK_URL:
            raise SystemExit(
                "SLACK_WEBHOOK_URL 미설정 — GitHub Actions 시크릿 등록 필요"
            )
        post_slack(config.SLACK_WEBHOOK_URL, payload, config.SLACK_TIMEOUT)
        print("Slack 전송 완료")
    return 1 if any(r.status == STATUS_FAILED for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
