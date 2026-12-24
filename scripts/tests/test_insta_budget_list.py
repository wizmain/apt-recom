"""budget_list 시리즈 테스트 — 선정 규칙·중단 조건·카드/캡션 조립 (DB·네트워크 불요)."""

import copy
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.insta_cards import cli, slides
from scripts.insta_cards.datasources import DataSourceError
from scripts.insta_cards.instagram.caption import build_caption
from scripts.insta_cards.publication import Series, to_json_dict, validate
from scripts.insta_cards.rotation import load_rotation, resolve
from scripts.insta_cards.series import budget_list

MODULE = "scripts.insta_cards.series.budget_list"
CLI_ARGS = {
    "--series": "budget-list",
    "--budget": "70000",
    "--min-budget-ratio": "0.85",
    "--min-area": "59",
    "--max-area": "60",
    "--min-smallest-area": "59",
    "--min-hhld": "300",
    "--max-subway-m": "500",
    "--min-trades": "3",
    "--max-per-sigungu": "2",
}


def make_args():
    return SimpleNamespace(
        budget=70000,
        min_budget_ratio=0.85,
        min_area=59.0,
        max_area=60.0,
        min_smallest_area=59.0,
        min_hhld=300,
        max_subway_m=500,
        min_trades=3,
        max_per_sigungu=2,
    )


def make_row(i, sigungu_code=None, **overrides):
    row = {
        "pnu": f"{1111111111111111110 + i}",
        "name": f"단지{i}",
        "sigungu_code": sigungu_code or f"41{i:03d}",
        "sido_name": "경기",
        "sigungu_group": "수원",
        "sigungu_name": "영통구",
        "household_count": 3000 - i,
        "built_year": "1997",
        "subway_distance_m": 385.9,
        "median_amount": 66500.0,
        "trade_count": 12,
    }
    return {**row, **overrides}


def make_publication(rows=None):
    with (
        patch(f"{MODULE}.open_local_db", return_value=MagicMock()),
        patch(f"{MODULE}.stale_trade_warning", return_value=None),
        patch(
            f"{MODULE}.fetch_candidates",
            return_value=rows or [make_row(i) for i in range(12)],
        ),
    ):
        return budget_list.run(
            make_args(),
            slug="budget-list-70000-59-20261224",
            status="draft",
            published_at=None,
            copy_overrides=None,
        )


class TestSelectListings(unittest.TestCase):
    def test_caps_each_sigungu_and_keeps_order(self):
        rows = [make_row(i, "41117") for i in range(5)]
        rows += [make_row(i) for i in range(5, 15)]
        picked = budget_list.select_listings(rows, 2)
        self.assertEqual(
            [r["name"] for r in picked],
            ["단지0", "단지1"] + [f"단지{i}" for i in range(5, 13)],
        )

    def test_stops_when_short_after_cap(self):
        rows = [make_row(i, "41117") for i in range(20)]
        with self.assertRaisesRegex(ValueError, "2곳 .*20곳"):
            budget_list.select_listings(rows, 2)


class TestFetchCandidates(unittest.TestCase):
    def test_empty_exclusion_list_stops_before_main_query(self):
        with (
            patch(f"{MODULE}.query_all", return_value=[]) as query,
            self.assertRaises(DataSourceError),
        ):
            budget_list.fetch_candidates(MagicMock(), make_args())
        self.assertEqual(query.call_count, 1)

    def test_placeholders_match_params_and_budget_floor(self):
        with patch(f"{MODULE}.query_all", side_effect=[[{"x": 1}], []]) as query:
            budget_list.fetch_candidates(MagicMock(), make_args())
        _, sql, params = query.call_args.args
        self.assertEqual(sql.count("%s"), len(params))
        self.assertEqual(params[-2:], [59500.0, 70000])
        self.assertIn("직거래", params)


class TestPublication(unittest.TestCase):
    def test_valid_and_numbered_by_household_order(self):
        pub = make_publication()
        validate(pub)
        self.assertEqual(pub.series, Series.BUDGET_LIST)
        self.assertEqual([i.rank for i in pub.items], list(range(1, 11)))
        self.assertIn("세대수 많은 순", " ".join(pub.methodology))

    def test_region_label_falls_back_to_sido_without_group(self):
        """서울·인천·군 단위는 sigungu extra 가 비어 있다 — 시도 이름으로 채운다."""
        self.assertEqual(budget_list._region_label(make_row(1)), "수원 영통구")
        seoul = make_row(1, sido_name="서울", sigungu_group=None, sigungu_name="중랑구")
        self.assertEqual(budget_list._region_label(seoul), "서울 중랑구")

    def test_missing_built_year_is_stated(self):
        rows = [make_row(i, built_year=None) for i in range(10)]
        pub = make_publication(rows)
        self.assertIn("정보 없음", slides.ranking_meta(pub, pub.items[0]))

    def test_map_cta_per_sido_most_common_first(self):
        rows = [make_row(i) for i in range(6)]
        rows += [make_row(i, sido_name="서울") for i in range(6, 10)]
        ctas = make_publication(rows).map_ctas
        self.assertEqual([c.keyword for c in ctas], ["경기", "서울"])
        self.assertEqual(ctas[0].filters["min_smallest_area"], 59)
        self.assertEqual(ctas[0].filters["max_price"], 70000)

    def test_slides_split_ten_items_in_two(self):
        pub = make_publication()
        rendered = slides.build_slides(pub)
        self.assertEqual(
            [name for name, _ in rendered],
            [
                "01-cover.png",
                "02-list-1.png",
                "03-list-2.png",
                "04-conditions.png",
                "05-caveats.png",
                "06-cta.png",
            ],
        )
        meta = slides.ranking_meta(pub, pub.items[0])
        self.assertEqual(meta, "수원 영통구 · 지하철 386m · 3,000세대 · 1997년")

    def test_caption_asks_to_save(self):
        caption = build_caption(to_json_dict(make_publication()))
        self.assertIn("저장해 두고", caption)
        self.assertNotIn("몇 위", caption)


class TestCliArgs(unittest.TestCase):
    def _run(self, **changes):
        merged = {**CLI_ARGS, **changes}
        argv = [x for k, v in merged.items() if v is not None for x in (k, v)]
        with patch(f"{MODULE}.run", return_value=make_publication()) as run:
            cli.main([*argv, "--dry-run"])
        return run

    def test_complete_args_reach_series(self):
        run = self._run()
        self.assertRegex(run.call_args.kwargs["slug"], r"^budget-list-70000-59-\d{8}$")

    def test_each_policy_value_is_required(self):
        # --min-hhld 는 다른 시리즈와 공용이라 기본값이 있다 — 필수 목록에서 제외.
        for flag in set(CLI_ARGS) - {"--series", "--min-hhld"}:
            with self.subTest(flag=flag), self.assertRaises(SystemExit):
                self._run(**{flag: None})

    def test_rejects_wide_or_inverted_area(self):
        for max_area in ("70", "59", "50"):
            with self.subTest(max_area=max_area), self.assertRaises(SystemExit):
                self._run(**{"--max-area": max_area})

    def test_rejects_ratio_out_of_range(self):
        for ratio in ("0", "1.2"):
            with self.subTest(ratio=ratio), self.assertRaises(SystemExit):
                self._run(**{"--min-budget-ratio": ratio})


class TestRotation(unittest.TestCase):
    def test_real_yaml_builds_parseable_command(self):
        """실 yaml 의 정책값이 명령에 모두 실리고 CLI 검증을 통과해야 한다."""
        cfg = copy.deepcopy(load_rotation())
        cfg["weekday_format"] = dict.fromkeys(cfg["weekday_format"], "budget_list")
        slot = resolve(cfg, date(2027, 1, 5))
        self.assertTrue(slot["slug"].startswith("budget-list-"))
        argv = slot["command"].split("scripts.insta_cards ", 1)[1].split()
        parser = cli.build_parser()
        args = parser.parse_args(argv)
        cli._validate_series_args(parser, Series.BUDGET_LIST, args)
        self.assertEqual(args.min_hhld, cfg["series"]["budget_list"]["min_hhld"])


if __name__ == "__main__":
    unittest.main()
