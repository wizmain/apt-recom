"""인스타 지표 수집·관문 판정 테스트 — 네트워크 없음."""

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts.insta_cards.instagram import insights
from scripts.insta_cards.instagram.api import InstagramClient

CRITERIA = insights.GateCriteria(
    start_date=date(2027, 1, 5),
    end_date=date(2027, 1, 30),
    judge_date=date(2027, 2, 6),
    min_median_reach=100,
    min_save_share_rate=0.01,
    min_link_clicks=20,
    min_passed=2,
)


def make_post(posted_on="2027-01-05", reach=100, saved=0, shares=0):
    return insights.PostInsight(
        media_id="1",
        posted_on=posted_on,
        headline="훅",
        permalink="",
        reach=reach,
        views=reach,
        saved=saved,
        shares=shares,
        likes=0,
        comments=0,
    )


class TestCollectPosts(unittest.TestCase):
    def _client(self, **media):
        client = MagicMock()
        client.list_recent_media.return_value = [
            {
                "id": "m1",
                "timestamp": "2026-12-23T15:30:00+0000",
                "caption": "첫 줄\n둘째 줄",
                "media_product_type": "FEED",
                "like_count": 3,
                "comments_count": 1,
                **media,
            }
        ]
        client.fetch_media_insights.side_effect = lambda _id, metrics: {
            m: 7 for m in metrics
        }
        return client

    def test_posted_date_is_kst(self):
        # UTC 12/23 15:30 = KST 12/24 00:30
        post = insights.collect_posts(self._client())[0]
        self.assertEqual(post.posted_on, "2026-12-24")
        self.assertEqual((post.headline, post.reach, post.likes), ("첫 줄", 7, 3))

    def test_reels_skip_feed_only_metrics(self):
        client = self._client(media_product_type="REELS")
        post = insights.collect_posts(client)[0]
        requested = client.fetch_media_insights.call_args.args[1]
        self.assertEqual(requested, insights.COMMON_MEDIA_METRICS)
        self.assertIsNone(post.follows)

    def test_missing_caption_does_not_crash(self):
        self.assertEqual(
            insights.collect_posts(self._client(caption=None))[0].headline, ""
        )


class TestGate(unittest.TestCase):
    def test_selects_only_experiment_window_inclusive(self):
        days = ["2027-01-04", "2027-01-05", "2027-01-30", "2027-01-31"]
        picked = insights.select_experiment_posts(
            [make_post(d) for d in days], CRITERIA
        )
        self.assertEqual([p.posted_on for p in picked], days[1:3])

    def test_passes_at_exact_thresholds(self):
        result = insights.evaluate_gate([make_post(reach=100, saved=1)], 20, CRITERIA)
        self.assertEqual(set(result.checks.values()), {True})
        self.assertTrue(result.passed)

    def test_two_of_three_is_enough_but_one_is_not(self):
        two = insights.evaluate_gate([make_post(reach=100, shares=1)], 0, CRITERIA)
        one = insights.evaluate_gate([make_post(reach=100)], 0, CRITERIA)
        self.assertTrue(two.passed)
        self.assertFalse(one.passed)

    def test_median_ignores_single_viral_post(self):
        posts = [make_post(reach=r) for r in (1, 1, 5000)]
        result = insights.evaluate_gate(posts, 0, CRITERIA)
        self.assertEqual(result.median_reach, 1)
        self.assertFalse(result.checks["도달 중앙값"])

    def test_zero_reach_and_no_posts_fail_safely(self):
        for posts in ([], [make_post(reach=0)]):
            result = insights.evaluate_gate(posts, 0, CRITERIA)
            self.assertEqual(result.save_share_rate, 0)
            self.assertFalse(result.passed)

    def test_criteria_load_from_real_yaml(self):
        from scripts.insta_cards.rotation import load_rotation

        criteria = insights.GateCriteria.from_config(load_rotation())
        self.assertLess(criteria.start_date, criteria.end_date)
        self.assertLess(criteria.end_date, criteria.judge_date)

    def test_report_marks_interim_until_judge_date(self):
        posts = [make_post(reach=1)]
        result = insights.evaluate_gate(posts, 0, CRITERIA)
        args = ({"username": "a"}, posts, result, CRITERIA)
        self.assertIn("중간 집계", insights.format_report(*args, date(2027, 2, 5)))
        self.assertIn("판정: 중단", insights.format_report(*args, date(2027, 2, 6)))


class TestLinkClicks(unittest.TestCase):
    def test_before_start_makes_no_call(self):
        client = MagicMock()
        now = datetime(2026, 12, 24, tzinfo=insights.KST)
        self.assertEqual(insights.collect_link_clicks(client, CRITERIA, now), 0)
        client.fetch_account_total.assert_not_called()

    def test_stops_at_end_of_judge_date(self):
        client = MagicMock()
        insights.collect_link_clicks(
            client, CRITERIA, datetime(2027, 3, 1, tzinfo=insights.KST)
        )
        _, since, until = client.fetch_account_total.call_args.args
        self.assertEqual(since, datetime(2027, 1, 5, tzinfo=insights.KST))
        self.assertEqual(until, datetime(2027, 2, 7, tzinfo=insights.KST))


class TestClientInsights(unittest.TestCase):
    def test_account_total_splits_over_30_days_without_overlap(self):
        client = InstagramClient("1784", "secret", "https://apt-recom.kr")
        since = datetime(2027, 1, 5, tzinfo=timezone.utc)
        until = since + timedelta(days=33)
        payload = {"data": [{"total_value": {"value": 4}}]}
        with patch.object(client, "_get", return_value=payload) as get:
            self.assertEqual(
                client.fetch_account_total("website_clicks", since, until), 8
            )
        first, second = (c.kwargs for c in get.call_args_list)
        self.assertEqual(first["until"], second["since"])
        self.assertEqual(second["until"], str(int(until.timestamp())))


class TestSnapshot(unittest.TestCase):
    def test_appends_one_line_per_run(self):
        now = datetime(2027, 1, 5, 9, tzinfo=insights.KST)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "log.jsonl"
            for _ in range(2):
                insights.append_snapshot(
                    {"followers_count": 1}, [make_post()], now, path
                )
            rows = [json.loads(x) for x in path.read_text("utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["posts"][0]["reach"], 100)


if __name__ == "__main__":
    unittest.main()
