"""게시물·계정 지표 수집과 실험 관문 판정.

2026-07~12 의 74건은 게시 성공 여부만 보고 도달을 확인하지 않아, 도달 1명인 발행이
5개월간 성공으로 보고됐다(PRD 2026-12-24). 이 모듈은 그 확인을 정례화한다.

- 조회: InstagramClient 의 지표 메서드만 사용한다 (토큰 마스킹·오류 처리 공유).
- 판정: evaluate_gate 는 순수 함수다. 기준값의 출처는 rotation.yaml 의 experiment.
- 저장: 실행마다 한 줄씩 누적한다 (reports/insta 는 로컬 전용).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from statistics import median

KST = timezone(timedelta(hours=9))
INSIGHTS_LOG_PATH = Path("reports/insta/insights-log.jsonl")
MEDIA_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S%z"

# 릴스에는 follows·profile_visits 지표가 없어 요청하면 400 이 난다 — 피드 게시물에만 붙인다.
COMMON_MEDIA_METRICS = ("reach", "views", "saved", "shares")
FEED_ONLY_MEDIA_METRICS = ("follows", "profile_visits")
FEED_PRODUCT_TYPE = "FEED"
LINK_CLICK_METRIC = "website_clicks"

RECENT_MEDIA_LIMIT = 25  # 주 3회 × 4주(12건) + 비교 게시분을 덮는 크기


@dataclass(frozen=True)
class PostInsight:
    media_id: str
    posted_on: str
    headline: str
    permalink: str
    reach: int
    views: int
    saved: int
    shares: int
    likes: int
    comments: int
    follows: int | None = None
    profile_visits: int | None = None


@dataclass(frozen=True)
class GateCriteria:
    start_date: date
    end_date: date
    judge_date: date
    min_median_reach: int
    min_save_share_rate: float
    min_link_clicks: int
    min_passed: int

    @classmethod
    def from_config(cls, cfg: dict) -> GateCriteria:
        section = cfg["experiment"]
        return cls(
            start_date=date.fromisoformat(section["start_date"]),
            end_date=date.fromisoformat(section["end_date"]),
            judge_date=date.fromisoformat(section["judge_date"]),
            min_median_reach=section["min_median_reach"],
            min_save_share_rate=section["min_save_share_rate"],
            min_link_clicks=section["min_link_clicks"],
            min_passed=section["min_passed"],
        )


@dataclass(frozen=True)
class GateResult:
    post_count: int
    median_reach: float
    save_share_rate: float
    link_clicks: int
    checks: dict[str, bool]
    passed: bool


def _posted_on_kst(timestamp: str) -> str:
    """API 는 UTC 로 준다 — 자정~09시(KST) 게시분이 전날로 잡히지 않게 변환한다."""
    posted_at = datetime.strptime(timestamp, MEDIA_TIMESTAMP_FORMAT)
    return posted_at.astimezone(KST).date().isoformat()


def collect_posts(client, limit: int = RECENT_MEDIA_LIMIT) -> list[PostInsight]:
    posts = []
    for media in client.list_recent_media(limit):
        metrics = COMMON_MEDIA_METRICS
        if media.get("media_product_type") == FEED_PRODUCT_TYPE:
            metrics += FEED_ONLY_MEDIA_METRICS
        values = client.fetch_media_insights(media["id"], metrics)
        posts.append(
            PostInsight(
                media_id=media["id"],
                posted_on=_posted_on_kst(media["timestamp"]),
                headline=(media.get("caption") or "").split("\n")[0],
                permalink=media.get("permalink", ""),
                likes=media.get("like_count", 0),
                comments=media.get("comments_count", 0),
                **values,
            )
        )
    return posts


def _kst_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=KST)


def collect_link_clicks(client, criteria: GateCriteria, now: datetime) -> int:
    """실험 시작일부터 판정일(포함)까지의 프로필 링크 클릭. 시작 전이면 0."""
    since = _kst_midnight(criteria.start_date)
    until = min(now, _kst_midnight(criteria.judge_date + timedelta(days=1)))
    if until <= since:
        return 0
    return client.fetch_account_total(LINK_CLICK_METRIC, since, until)


def select_experiment_posts(
    posts: list[PostInsight], criteria: GateCriteria
) -> list[PostInsight]:
    start, end = criteria.start_date.isoformat(), criteria.end_date.isoformat()
    return [p for p in posts if start <= p.posted_on <= end]


def evaluate_gate(
    posts: list[PostInsight], link_clicks: int, criteria: GateCriteria
) -> GateResult:
    """실험 기간 게시물로 관문을 계산한다. 도달이 0이면 저장·공유율은 0 으로 본다."""
    total_reach = sum(p.reach for p in posts)
    median_reach = median(p.reach for p in posts) if posts else 0
    rate = sum(p.saved + p.shares for p in posts) / total_reach if total_reach else 0.0
    checks = {
        "도달 중앙값": median_reach >= criteria.min_median_reach,
        "저장·공유율": rate >= criteria.min_save_share_rate,
        "링크 클릭": link_clicks >= criteria.min_link_clicks,
    }
    return GateResult(
        post_count=len(posts),
        median_reach=median_reach,
        save_share_rate=rate,
        link_clicks=link_clicks,
        checks=checks,
        passed=sum(checks.values()) >= criteria.min_passed,
    )


def append_snapshot(
    account: dict,
    posts: list[PostInsight],
    now: datetime,
    path: Path = INSIGHTS_LOG_PATH,
) -> None:
    record = {
        "ts": now.astimezone(KST).isoformat(timespec="seconds"),
        "followers": account.get("followers_count"),
        "media_count": account.get("media_count"),
        "posts": [asdict(p) for p in posts],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def format_report(
    account: dict,
    posts: list[PostInsight],
    result: GateResult,
    criteria: GateCriteria,
    today: date,
) -> str:
    lines = [
        f"@{account.get('username', '?')} · 팔로워 {account.get('followers_count', '?')}명",
        "",
        "게시일      도달  조회  저장  공유  좋아요  첫 줄",
    ]
    lines += [
        f"{p.posted_on} {p.reach:>5} {p.views:>5} {p.saved:>5} {p.shares:>5} "
        f"{p.likes:>6}  {p.headline[:40]}"
        for p in posts
    ]
    lines += ["", f"[실험] {criteria.start_date} ~ {criteria.end_date}"]
    if result.post_count == 0:
        lines.append("  실험 기간 게시물이 아직 없습니다.")
        return "\n".join(lines)

    actuals = {
        "도달 중앙값": f"{result.median_reach:g}명 (기준 {criteria.min_median_reach}명)",
        "저장·공유율": f"{result.save_share_rate:.1%} (기준 {criteria.min_save_share_rate:.1%})",
        "링크 클릭": f"{result.link_clicks}회 (기준 {criteria.min_link_clicks}회)",
    }
    lines.append(f"  게시물 {result.post_count}건")
    lines += [
        f"  {'충족' if ok else '미달'}  {name}: {actuals[name]}"
        for name, ok in result.checks.items()
    ]
    if today < criteria.judge_date:
        lines.append(f"  중간 집계입니다 — 판정일 {criteria.judge_date}")
    else:
        lines.append(
            f"  판정: {'계속' if result.passed else '중단 후 검색 유입으로 전환'}"
        )
    return "\n".join(lines)
