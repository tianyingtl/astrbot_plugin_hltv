import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from bs4 import BeautifulSoup
from PIL import Image, ImageChops, ImageFont


astrbot = types.ModuleType("astrbot")
astrbot_api = types.ModuleType("astrbot.api")
astrbot_api.logger = types.SimpleNamespace(error=lambda *args: None, warning=lambda *args: None)
astrbot.api = astrbot_api
sys.modules.setdefault("astrbot", astrbot)
sys.modules.setdefault("astrbot.api", astrbot_api)

from core.client import HltvClient, HltvError
from core.formatter import (
    format_event_player_stats,
    format_live,
    format_map_rating,
    format_map_started,
    format_match_finished,
    format_news,
    format_news_detail,
    format_player,
    format_team,
    news_titles,
)
from core.renderer import (
    BACKGROUND_POOL,
    BUNDLED_FONT,
    BUNDLED_FONT_BOLD,
    CARD_BASE_BACKGROUND,
    CARD_SIZE,
    DEFAULT_OUTPUT_DIR,
    PLAYER_CARD_SIZE,
    RATING_CARD_SIZE,
    LIVE_DETAIL_CARD_SIZE,
    TOP20_CARD_SIZE,
    WIDE_BACKGROUND,
    _pick_background,
    render_event_stats_card,
    render_events_card,
    render_live_card,
    render_live_detail_card,
    render_matches_card,
    render_news_card,
    render_player_card,
    render_rating_card,
    render_ranking_card,
    render_results_card,
    render_team_card,
    render_top20_card,
    render_top20_player_card,
)
from core.subscriptions import (
    LiveSubscriptionStore,
    SpoilerDelayStore,
    advance_subscription,
)
from core.storage import migrate_legacy_data, plugin_data_dir
from core.translator import Translator


class LiveFormatTests(unittest.TestCase):
    def test_current_map_score_is_above_series_score(self):
        text = format_live(
            [
                {
                    "team1": "Wildcard",
                    "team2": "MongolZ",
                    "best_of": "BO3",
                    "maps_score": "0:1",
                    "current_map": "当前 Ancient 4:8",
                    "event": "IEM Cologne",
                    "rating": 3,
                }
            ]
        )

        self.assertLess(
            text.index("小局  Ancient 4:8"),
            text.index("大局  BO3  Wildcard 0:1 MongolZ"),
        )
        self.assertIn("MATCH 01  |  LIVE  ★★★", text)

    def test_small_score_row_is_kept_when_hltv_has_not_synced(self):
        text = format_live(
            [{"team1": "100 Thieves", "team2": "Spirit"}]
        )

        self.assertLess(text.index("小局"), text.index("大局"))
        self.assertIn("当前地图暂未同步", text)
        self.assertIn("大局  100 Thieves vs Spirit  ·  比分暂未同步", text)
        self.assertNotIn("0:0", text)


class NewsTitleTests(unittest.TestCase):
    def test_news_keeps_chinese_and_english_titles(self):
        item = {
            "title": "Spirit complete a flawless series",
            "title_zh": "Spirit 完成零失误系列赛",
            "featured": True,
        }

        self.assertEqual(
            news_titles(item),
            ("Spirit 完成零失误系列赛", "Spirit complete a flawless series"),
        )
        listing = format_news([item], 10)
        detail = format_news_detail(
            item["title_zh"],
            ["正文"],
            "https://www.hltv.org/news/1/example",
            original_title=item["title"],
        )
        self.assertLess(listing.index(item["title_zh"]), listing.index(item["title"]))
        self.assertIn(f"EN: {item['title']}", listing)
        self.assertIn(f"EN: {item['title']}", detail)

    def test_failed_translation_does_not_duplicate_english_title(self):
        title = "Translation service unavailable"
        item = {"title": title, "title_zh": title}

        self.assertEqual(news_titles(item), (title, ""))
        self.assertEqual(format_news([item], 10).count(title), 1)

    def test_homepage_parser_uses_todays_news_instead_of_event_feed(self):
        page = BeautifulSoup(
            """
            <div class="news-list-header">BLAST Bounty S2 Finals</div>
            <div class="standard-box standard-list">
              <a class="newsline article" href="/news/1/live-updates">
                <div class="newstext">Featured live update</div>
              </a>
            </div>
            <div class="news-list-header">Today's news</div>
            <div class="standard-box standard-list">
              <a class="newsline article" href="/news/2/today-one">
                <div class="newstext">Today's first story</div>
                <div class="newsrecent">an hour ago</div>
              </a>
              <a class="newsline article" href="/news/3/today-two">
                <div class="newstext">Today's second story</div>
                <div class="newsrecent">two hours ago</div>
              </a>
            </div>
            <div class="news-list-header">Yesterday's news</div>
            <div class="standard-box standard-list">
              <a class="newsline article" href="/news/4/yesterday">
                <div class="newstext">Yesterday's story</div>
              </a>
            </div>
            """,
            "lxml",
        )

        items = HltvClient._parse_homepage_news(page)

        self.assertEqual(
            [item["title"] for item in items],
            ["Today's first story", "Today's second story"],
        )


class EventStatsTests(unittest.TestCase):
    @staticmethod
    def _result():
        introduction = {
            "data": {
                "basic": {
                    "tt_id": "csgo_tt_9327",
                    "name_en": "1win Private Club Season 1",
                    "name_zh": "1win Private Club 第1季",
                    "start_time": "2026-09-25 00:00:00",
                    "end_time": "2026-09-28 23:59:59",
                    "status": "past",
                },
                "cur_team_rank": [
                    {"team": {"logo": "nip.png", "name": "Ninjas in Pyjamas"}},
                    {"team": {"logo": "gl.png", "name": "GamerLegion"}},
                ],
            }
        }
        stats = {
            "data": {
                "player_data": [
                    {
                        "rank": "2",
                        "name": "Krimbo",
                        "team_logo": "nip.png",
                        "country_name": "德国",
                        "map_count": "12",
                        "kd": "1.18",
                        "kd_diff": "+28",
                        "adr": "76.0",
                        "kast": "76.5%",
                        "rating": "1.22",
                    },
                    {
                        "rank": "1",
                        "name": "adamb",
                        "team_logo": "nip.png",
                        "country_name": "瑞典",
                        "map_count": "12",
                        "kd": "1.17",
                        "kd_diff": "+28",
                        "adr": "75.2",
                        "kast": "74.7%",
                        "rating": "1.23",
                    },
                    {
                        "rank": "12",
                        "name": "beastik",
                        "team_logo": "gl.png",
                        "country_name": "捷克",
                        "map_count": "10",
                        "kd": "1.01",
                        "kd_diff": "+2",
                        "adr": "73.6",
                        "kast": "73.4%",
                        "rating": "1.08",
                    },
                ]
            }
        }
        return HltvClient._parse_event_player_stats(
            introduction, stats, "csgo_tt_9327"
        )

    def test_parser_maps_teams_and_sorts_official_rank(self):
        result = self._result()
        self.assertEqual(
            [item["nickname"] for item in result["players"]],
            ["adamb", "Krimbo", "beastik"],
        )
        self.assertEqual(result["players"][0]["team"], "Ninjas in Pyjamas")
        self.assertEqual(result["players"][-1]["team"], "GamerLegion")
        self.assertEqual(result["event"]["title_zh"], "1win Private Club 第1季")

    def test_event_search_scoring_handles_included_titles(self):
        candidate = {"title": "1win Private Club Season 1", "title_zh": ""}
        self.assertEqual(
            HltvClient._stats_event_score("1win Private Club Season 1", candidate),
            1.0,
        )
        self.assertGreaterEqual(
            HltvClient._stats_event_score("1win Private Club", candidate),
            0.82,
        )
        chinese = {"title": "1win Private Club 第1季", "title_zh": ""}
        self.assertEqual(
            HltvClient._stats_event_score("1win Private Club Season 1", chinese),
            1.0,
        )

    def test_default_event_prefers_current_s_tier_event(self):
        selected = HltvClient._select_default_event_candidate(
            [
                {
                    "tt_id": "csgo_tt_1",
                    "title": "Current S Tier",
                    "grade": "7",
                    "status": "live",
                    "end_date": "2026-10-20 23:59:59",
                },
                {
                    "tt_id": "csgo_tt_2",
                    "title": "Current A+ Tier",
                    "grade": "3",
                    "status": "live",
                    "end_date": "2026-10-22 23:59:59",
                },
                {
                    "tt_id": "csgo_tt_3",
                    "title": "Recent S Tier",
                    "grade": "2",
                    "status": "past",
                    "end_date": "2026-10-19 04:59:59",
                },
            ],
            "2026-10-19 18:00:00",
        )

        self.assertEqual(selected["tt_id"], "csgo_tt_1")

    def test_default_event_falls_back_to_latest_finished_s_tier(self):
        selected = HltvClient._select_default_event_candidate(
            [
                {
                    "tt_id": "csgo_tt_1",
                    "title": "Current A+ Tier",
                    "grade": "3",
                    "status": "live",
                    "end_date": "2026-10-22 23:59:59",
                },
                {
                    "tt_id": "csgo_tt_2",
                    "title": "Future S Tier",
                    "grade": "2",
                    "status": "upcoming",
                    "end_date": "2026-11-08 23:59:59",
                },
                {
                    "tt_id": "csgo_tt_3",
                    "title": "Older S Tier",
                    "grade": "2",
                    "status": "past",
                    "end_date": "2026-09-21 03:59:59",
                },
                {
                    "tt_id": "csgo_tt_4",
                    "title": "Thunderpick World Championship 2026",
                    "grade": "2",
                    "status": "past",
                    "end_date": "2026-10-19 04:59:59",
                },
            ],
            "2026-10-19 18:00:00",
        )

        self.assertEqual(selected["tt_id"], "csgo_tt_4")

    def test_text_keeps_selected_player_outside_top_n(self):
        result = self._result()
        text = format_event_player_stats(result, 2, "beastik")
        self.assertIn("▶ #12 beastik", text)
        self.assertIn("GamerLegion", text)

    def test_event_stats_reverse_keeps_official_rank_and_team_view(self):
        result = self._result()
        text = format_event_player_stats(
            result,
            2,
            team_name="Ninjas in Pyjamas",
            reverse=True,
        )

        self.assertIn("显示倒数 2 名", text)
        self.assertIn("  #12 beastik", text)
        self.assertIn("▶ #2 Krimbo", text)
        self.assertIn("▶ #1 adamb", text)

    def test_card_is_nonblank_and_keeps_background_visible(self):
        result = self._result()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            red, blue = root / "red.png", root / "blue.png"
            Image.new("RGB", (1600, 800), (220, 40, 40)).save(red)
            Image.new("RGB", (1600, 800), (40, 40, 220)).save(blue)
            red_card = render_event_stats_card(
                result,
                player_name="beastik",
                max_items=2,
                background_path=red,
                output_dir=root / "red",
            )
            blue_card = render_event_stats_card(
                result,
                player_name="beastik",
                max_items=2,
                background_path=blue,
                output_dir=root / "blue",
            )
            with Image.open(red_card) as red_image, Image.open(blue_card) as blue_image:
                flat = Image.new("RGB", red_image.size, red_image.getpixel((0, 0)))
                self.assertIsNotNone(ImageChops.difference(red_image, flat).getbbox())
                self.assertNotEqual(
                    red_image.convert("RGB").getpixel((100, 240)),
                    blue_image.convert("RGB").getpixel((100, 240)),
                )

    def test_card_extends_for_thirty_stats_rows_and_team_highlight(self):
        players = [
            {
                "rank": str(rank),
                "nickname": f"Player {rank}",
                "team": "FaZe" if rank in {12, 34, 39} else f"Team {rank % 8}",
                "maps": "12",
                "kd": "1.00",
                "kd_diff": "0",
                "adr": "70.0",
                "kast": "70%",
                "rating": "1.00",
            }
            for rank in range(1, 41)
        ]
        result = {"event": {"tt_id": "test", "title": "Test Event"}, "players": players}
        with tempfile.TemporaryDirectory() as temp:
            path = render_event_stats_card(
                result,
                team_name="FaZe",
                max_items=30,
                output_dir=Path(temp),
            )
            with Image.open(path) as image:
                self.assertEqual(image.size, (1600, 1946))
                self.assertIsNotNone(
                    ImageChops.difference(
                        image, Image.new("RGB", image.size, image.getpixel((0, 0)))
                    ).getbbox()
                )

    def test_stats_card_accepts_one_hundred_rows(self):
        players = [
            {
                "rank": str(rank),
                "nickname": f"Player {rank}",
                "team": f"Team {rank % 8}",
                "maps": "12",
                "kd": "1.00",
                "kd_diff": "0",
                "adr": "70.0",
                "kast": "70%",
                "rating": "1.00",
            }
            for rank in range(1, 101)
        ]
        result = {"event": {"tt_id": "test", "title": "Test Event"}, "players": players}
        with tempfile.TemporaryDirectory() as temp:
            path = render_event_stats_card(
                result,
                max_items=100,
                output_dir=Path(temp),
            )
            with Image.open(path) as image:
                self.assertEqual(image.size, (1600, 5546))

    def test_stats_card_cache_name_changes_with_limit(self):
        players = [
            {
                "rank": str(rank),
                "nickname": f"Player {rank}",
                "team": f"Team {rank % 8}",
            }
            for rank in range(1, 101)
        ]
        result = {"event": {"tt_id": "test", "title": "Test Event"}, "players": players}
        with tempfile.TemporaryDirectory() as temp:
            path_30 = render_event_stats_card(
                result,
                max_items=30,
                background_path=CARD_BASE_BACKGROUND,
                output_dir=Path(temp),
            )
            path_100 = render_event_stats_card(
                result,
                max_items=100,
                background_path=CARD_BASE_BACKGROUND,
                output_dir=Path(temp),
            )

        self.assertNotEqual(path_30.name, path_100.name)



class Top20Tests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _archive(year: int, ranks: range, *, final: bool = False):
        links = "".join(
            f'<a href="/news/{40000 + rank}/top-20-players-of-{year}-player-{rank}-{rank}">'
            f'Top 20 players of {year}: Player {rank} ({rank}) 2024-01-01 10 comments</a>'
            for rank in ranks
        )
        if final:
            links += (
                f'<a href="/news/49999/top-20-players-of-{year}-final-list">'
                f'Top 20 players of {year}: final list</a>'
            )
        return BeautifulSoup(links, "lxml")

    async def test_top20_falls_back_to_official_image_when_fivee_fails(self):
        january = BeautifulSoup(
            """
            <a href="/news/40000/unrelated">Other news</a>
            <a href="/news/40002/top-20-players-of-2023-final-three-to-be-unveiled">
              Top 20 players of 2023: final three to be unveiled
            </a>
            <a href="/news/40001/top-20-players-of-2023-final-list">
              Top 20 players of 2023: final list
            </a>
            """,
            "lxml",
        )
        article = BeautifulSoup(
            """
            <meta property="og:image" content="https://img-cdn.hltv.org/gallerypicture/cover.jpg">
            <article class="newsitem">
              <img src="/img/static/flags/30x20/DK.gif" class="flag">
              <figure>
                <img data-src="https://img-cdn.hltv.org/gallerypicture/top20-2023.png"
                     alt="Top 20 players of 2023 final ranking">
              </figure>
            </article>
            """,
            "lxml",
        )
        expected = Path("D:/temp222/top20_2023.png")
        client = HltvClient(cache_ttl=300)

        async def download(url, *_args, **_kwargs):
            if "oss.5eplay.com" in url:
                raise HltvError("5E 图片暂时不可用。")
            return expected

        client._download_top20_image = AsyncMock(side_effect=download)

        class FakeHltv:
            USE_PROXY = False
            session = object()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def _fetch(self, url):
                return article if "/news/40001/" in url else january

        fake_hltv = FakeHltv()
        with patch("core.client.Hltv", return_value=fake_hltv), patch.object(
            client, "_fetch_page", new=fake_hltv._fetch
        ):
            result = await client.get_top20(2023)

        self.assertEqual(result["image_path"], expected)
        self.assertEqual(result["players"], [])
        self.assertEqual(
            client._parse_top20_article_url(january, 2023),
            "https://www.hltv.org/news/40001/top-20-players-of-2023-final-list",
        )
        self.assertEqual(
            client._parse_top20_image_url(article, 2023),
            "https://img-cdn.hltv.org/gallerypicture/top20-2023.png",
        )
        self.assertEqual(client._download_top20_image.await_count, 2)
        self.assertEqual(
            client._download_top20_image.await_args_list[0].args[:2],
            (
                "https://oss.5eplay.com/editor/20241225/3c187f9d1fb3d64caa1ae4b6b2ae31df.png",
                2023,
            ),
        )
        self.assertEqual(
            client._download_top20_image.await_args_list[0].kwargs["referer"],
            "https://csgo.5eplay.com/article/241225dr0172",
        )
        self.assertEqual(
            client._download_top20_image.await_args_list[1],
            call(
                "https://img-cdn.hltv.org/gallerypicture/top20-2023.png",
                2023,
                referer="https://www.hltv.org/news/40001/top-20-players-of-2023-final-list",
                session=fake_hltv.session,
                proxy=None,
            ),
        )

    async def test_historical_top20_uses_fivee_finished_poster(self):
        posters = {
            2013: (
                "https://csgo.5eplay.com/article/241203sredm0",
                "https://oss.5eplay.com/editor/20241203/cefd72f358ccaf2e07fb17df5f7a01e4.png",
            ),
            2014: (
                "https://csgo.5eplay.com/article/241203lys127",
                "https://oss.5eplay.com/editor/20241204/fb37ad1a8245978a3ce7171f0f7cfdf3.png",
            ),
            2015: (
                "https://csgo.5eplay.com/article/241203epzqv5",
                "https://oss.5eplay.com/editor/20241208/c79e22058dd2bbe7ffb88482db054a44.png",
            ),
        }
        client = HltvClient(cache_ttl=0)
        for year, (article_url, image_url) in posters.items():
            with self.subTest(year=year):
                expected = Path(f"D:/cache/top20-{year}.png")
                client._download_top20_image = AsyncMock(return_value=expected)
                with patch("core.client.Hltv", None):
                    result = await client.get_top20(year)

                self.assertEqual(result["image_path"], expected)
                self.assertEqual(result["players"], [])
                client._download_top20_image.assert_awaited_once_with(
                    image_url,
                    year,
                    referer=article_url,
                )

    def test_old_top20_video_recap_and_twitter_image_are_resolved(self):
        archive = BeautifulSoup(
            '<a href="/news/14029/video-top-20-players-of-2014">Video</a>',
            "lxml",
        )
        article = BeautifulSoup(
            '<blockquote class="twitter-tweet"><img '
            'src="http://pbs.twimg.com/media/B77G8-0IIAAEGLZ.png"></blockquote>',
            "lxml",
        )

        self.assertEqual(
            HltvClient._parse_top20_article_url(archive, 2014),
            "https://www.hltv.org/news/14029/video-top-20-players-of-2014",
        )
        self.assertEqual(
            HltvClient._parse_top20_image_url(article, 2014),
            "https://pbs.twimg.com/media/B77G8-0IIAAEGLZ.png",
        )

    def test_top20_archive_keeps_player_country(self):
        archive = BeautifulSoup(
            '<a href="/news/14010/top-20-players-of-2014-get-right-1">'
            '<img class="newsflag flag" title="Sweden">'
            'Top 20 players of 2014: GeT_RiGhT (1)</a>',
            "lxml",
        )

        players = HltvClient._parse_top20_players([archive], 2014)

        self.assertEqual(players[0]["country"], "Sweden")

    async def test_top20_text_query_reads_archives_without_downloading_poster(self):
        january = self._archive(2023, range(1, 9))
        december = self._archive(2023, range(9, 21))
        client = HltvClient(cache_ttl=300)
        client._download_top20_image = AsyncMock()

        class FakeHltv:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def _fetch(self, url):
                return december if url.endswith("/december") else january

        fake_hltv = FakeHltv()
        with patch("core.client.Hltv", return_value=fake_hltv), patch.object(
            client, "_fetch_page", new=fake_hltv._fetch
        ):
            players = await client.get_top20_players(2023)

        self.assertEqual(len(players), 20)
        self.assertEqual(players[0]["name"], "Player 1")
        self.assertEqual(players[-1]["name"], "Player 20")
        client._download_top20_image.assert_not_awaited()

    async def test_top20_falls_back_to_archive_ranking_when_cdn_is_forbidden(self):
        january = self._archive(2023, range(1, 9), final=True)
        december = self._archive(2023, range(9, 21))
        article = BeautifulSoup(
            """
            <figure>
              <img src="https://img-cdn.hltv.org/gallerypicture/top20-2023.png"
                   alt="Top 20 players of 2023 final ranking">
            </figure>
            """,
            "lxml",
        )
        client = HltvClient(cache_ttl=300)
        client._download_top20_image = AsyncMock(
            side_effect=HltvError("HLTV TOP20 图片下载失败（HTTP 403）。")
        )

        class FakeHltv:
            USE_PROXY = False
            session = object()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def _fetch(self, url):
                if url.endswith("/december"):
                    return december
                if "/news/49999/" in url:
                    return article
                return january

        fake_hltv = FakeHltv()
        with patch("core.client.Hltv", return_value=fake_hltv), patch.object(
            client, "_fetch_page", new=fake_hltv._fetch
        ):
            result = await client.get_top20(2023)

        self.assertIsNone(result["image_path"])
        self.assertEqual(len(result["players"]), 20)
        self.assertEqual(result["players"][0]["rank"], 1)
        self.assertEqual(result["players"][0]["name"], "Player 1")
        self.assertEqual(result["players"][-1]["rank"], 20)
        self.assertEqual(result["players"][-1]["name"], "Player 20")

    async def test_top20_uses_archive_when_year_has_no_final_list_article(self):
        january = self._archive(2023, range(1, 16))
        december = self._archive(2023, range(16, 21))
        client = HltvClient(cache_ttl=300)
        client._download_top20_image = AsyncMock(
            side_effect=HltvError("5E 图片暂时不可用。")
        )

        class FakeHltv:
            USE_PROXY = False
            session = object()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def _fetch(self, url):
                return december if url.endswith("/december") else january

        fake_hltv = FakeHltv()
        with patch("core.client.Hltv", return_value=fake_hltv), patch.object(
            client, "_fetch_page", new=fake_hltv._fetch
        ):
            result = await client.get_top20(2023)

        self.assertIsNone(result["image_path"])
        self.assertEqual(len(result["players"]), 20)
        client._download_top20_image.assert_awaited_once()

    async def test_top20_player_returns_article_and_falls_back_when_image_is_forbidden(self):
        january = BeautifulSoup(
            """
            <a href="/news/43505/top-20-players-of-2025-niko-18">
              Top 20 players of 2025: NiKo (18) 2025-12-26 285 comments
            </a>
            """,
            "lxml",
        )
        article = BeautifulSoup(
            """
            <meta property="og:description" content="NiKo sets a new Top 20 record.">
            <meta property="og:image" content="https://img-cdn.hltv.org/gallerypicture/share.jpg">
            <article class="newsitem standard-box">
              <h1 class="headline">Top 20 players of 2025: NiKo (18)</h1>
              <div class="newstext-con">
                <div class="image-con"><img class="image"
                  src="https://img-cdn.hltv.org/gallerypicture/niko-top18.png"></div>
                <a class="news-read-more-1"><img class="news-read-more-image"
                  src="https://img-cdn.hltv.org/gallerypicture/unrelated.jpg"></a>
              </div>
            </article>
            """,
            "lxml",
        )
        client = HltvClient(cache_ttl=300)
        client._download_top20_image = AsyncMock(
            side_effect=HltvError("HLTV TOP20 图片下载失败（HTTP 403）。")
        )

        class FakeHltv:
            USE_PROXY = False
            session = object()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def _fetch(self, url):
                return article if "/news/43505/" in url else january

        fake_hltv = FakeHltv()
        with patch("core.client.Hltv", return_value=fake_hltv), patch.object(
            client, "_fetch_page", new=fake_hltv._fetch
        ):
            result = await client.get_top20_player(2025, 18)

        self.assertEqual(result["name"], "NiKo")
        self.assertEqual(result["rank"], 18)
        self.assertEqual(result["title"], "Top 20 players of 2025: NiKo (18)")
        self.assertEqual(result["description"], "NiKo sets a new Top 20 record.")
        self.assertEqual(
            result["url"],
            "https://www.hltv.org/news/43505/top-20-players-of-2025-niko-18",
        )
        self.assertIsNone(result["image_path"])
        client._download_top20_image.assert_awaited_once_with(
            "https://img-cdn.hltv.org/gallerypicture/niko-top18.png",
            2025,
            referer=result["url"],
            session=fake_hltv.session,
            proxy=None,
        )

    def test_browser_fingerprint_session_downloads_official_cdn_image(self):
        output = BytesIO()
        Image.new("RGB", (800, 900), "white").save(output, "JPEG")
        image_body = output.getvalue()
        article_url = "https://www.hltv.org/news/43505/top-20-players-of-2025-niko-18"
        image_url = "https://img-cdn.hltv.org/gallerypicture/niko-top18.png"

        class FakeResponse:
            def __init__(self, url, body):
                self.status_code = 200
                self.url = url
                self.content = body

        class FakeCurlSession:
            instance = None

            def __init__(self, **kwargs):
                self.options = kwargs
                self.calls = []
                self.closed = False
                FakeCurlSession.instance = self

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                body = image_body if url == image_url else b"<html></html>"
                return FakeResponse(url, body)

            def close(self):
                self.closed = True

        with patch("core.client.CurlSession", FakeCurlSession, create=True):
            body = HltvClient._download_top20_image_browser(
                image_url,
                referer=article_url,
                proxy=None,
                timeout=30,
            )

        session = FakeCurlSession.instance
        self.assertEqual(body, image_body)
        self.assertEqual(session.options["impersonate"], "chrome")
        self.assertEqual([call[0] for call in session.calls], [image_url])
        self.assertEqual(session.calls[0][1]["referer"], article_url)
        self.assertTrue(session.closed)

    async def test_protected_image_hosts_use_browser_fingerprint_route(self):
        output = BytesIO()
        Image.new("RGB", (800, 900), "white").save(output, "JPEG")
        image_body = output.getvalue()
        article_url = "https://www.hltv.org/news/1/top-20-test"
        image_urls = (
            "https://img-cdn.hltv.org/gallerypicture/browser-route-test.png",
            "https://pbs.twimg.com/media/annual-recap.png",
            "https://oss.5eplay.com/img/20160111/player.jpeg",
        )

        for image_url in image_urls:
            with (
                self.subTest(image_url=image_url),
                tempfile.TemporaryDirectory() as tmp,
                patch("core.client.CurlSession", object()),
                patch("core.client.plugin_data_dir", return_value=Path(tmp)),
                patch.object(
                    HltvClient,
                    "_download_top20_image_browser",
                    return_value=image_body,
                ) as browser_download,
            ):
                result = await HltvClient(cache_ttl=0)._download_top20_image(
                    image_url,
                    2025,
                    referer=article_url,
                )

            self.assertEqual(result.suffix, ".jpg")
            browser_download.assert_called_once_with(
                image_url,
                referer=article_url,
                proxy=None,
                timeout=30,
            )

    def test_top20_player_fallback_card_renders(self):
        item = {
            "year": 2025,
            "rank": 18,
            "name": "NiKo",
            "title": "Top 20 players of 2025: NiKo (18)",
            "description": "A stable season with several deep tournament runs.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            output = render_top20_player_card(
                item,
                background_path=CARD_BASE_BACKGROUND,
                output_dir=Path(tmp),
            )
            with Image.open(output) as card:
                self.assertEqual(card.size, CARD_SIZE)
                self.assertIsNotNone(card.getbbox())

    def test_top20_fallback_card_renders_all_twenty_players(self):
        players = [
            {"rank": rank, "name": f"Player {rank}"}
            for rank in range(1, 21)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            output = render_top20_card(
                players,
                2023,
                background_path=CARD_BASE_BACKGROUND,
                output_dir=Path(tmp),
            )
            with Image.open(output) as card:
                self.assertEqual(card.size, TOP20_CARD_SIZE)
                self.assertIsNotNone(card.getbbox())


class MatchSnapshotTests(unittest.TestCase):
    HTML = """
    <div class="countdown">Match over</div>
    <div class="padding preformatted-text">Best of 3 (LAN)</div>
    <div class="team1-gradient"><div class="teamName">100 Thieves</div></div>
    <div class="team2-gradient"><div class="teamName">Spirit</div></div>
    <div class="timeAndEvent"><div class="event">BLAST Bounty</div></div>
    <div class="mapholder">
      <div class="mapname">Anubis</div>
      <div class="results played">
        <div class="results-left"><div class="results-team-score">11</div></div>
        <div class="results-right won"><div class="results-team-score">13</div></div>
      </div>
    </div>
    <div class="mapholder">
      <div class="mapname">Mirage</div>
      <div class="results played">
        <div class="results-left won"><div class="results-team-score">13</div></div>
        <div class="results-right"><div class="results-team-score">4</div></div>
      </div>
    </div>
    <div class="stats-content" id="all-content">
      <table class="totalstats">
        <tr class="header-row"><td class="teamName">100 Thieves</td><td class="ratingDesc">3.0</td></tr>
        <tr><td class="player-nick">sirah</td><td class="rating">1.23</td></tr>
      </table>
      <table class="totalstats">
        <tr class="header-row"><td class="teamName">Spirit</td></tr>
        <tr><td class="player-nick">donk</td><td class="rating">1.61</td></tr>
      </table>
    </div>
    """

    def test_finished_match_includes_series_score_and_ratings(self):
        snapshot = HltvClient._parse_match_snapshot(BeautifulSoup(self.HTML, "lxml"))

        self.assertEqual(snapshot["status"], "finished")
        self.assertEqual(snapshot["best_of"], "BO3")
        self.assertEqual(snapshot["maps_score"], "1:1")
        self.assertEqual(snapshot["rating_version"], "3.0")
        self.assertEqual(
            snapshot["ratings"][1]["players"][0],
            {"nickname": "donk", "rating": "1.61"},
        )

        notice = format_match_finished(snapshot)
        self.assertIn("100 Thieves 1:1 Spirit", notice)
        self.assertIn("donk 1.61", notice)

    def test_rating_parser_keeps_full_hltv_columns(self):
        container = BeautifulSoup(
            """
            <div class="stats-content">
              <table class="totalstats">
                <tr class="header-row">
                  <td class="teamName">FaZe</td>
                  <td>K-D</td><td>Swing</td><td>ADR</td><td>KAST</td>
                  <td>Rating <span class="ratingDesc">3.0</span></td>
                </tr>
                <tr>
                  <td>
                    <span class="player-nick">Twistzz</span>
                    <span class="statsPlayerName">Russel 'Twistzz' Van Dulken</span>
                  </td>
                  <td class="kd">43-45</td>
                  <td class="roundSwing">+2.07%</td>
                  <td class="adr">72.6</td>
                  <td class="kast">76.9%</td>
                  <td class="rating">1.10</td>
                </tr>
              </table>
            </div>
            """,
            "lxml",
        ).div

        version, teams = HltvClient._parse_rating_container(container)

        self.assertEqual(version, "3.0")
        self.assertEqual(
            teams[0]["players"][0],
            {
                "nickname": "Twistzz",
                "name": "Russel 'Twistzz' Van Dulken",
                "kd": "43-45",
                "swing": "+2.07%",
                "adr": "72.6",
                "kast": "76.9%",
                "rating": "1.10",
            },
        )

    def test_live_snapshot_includes_completed_map_ratings(self):
        page = BeautifulSoup(
            """
            <div class="countdown">LIVE</div>
            <div class="team1-gradient"><div class="teamName">Team A</div></div>
            <div class="team2-gradient"><div class="teamName">Team B</div></div>
            <div class="mapholder">
              <div class="mapname">Nuke</div>
              <div class="results played">
                <div class="results-team-score">13</div>
                <div class="results-team-score">7</div>
              </div>
              <a class="results-stats" href="/stats/matches/mapstatsid/123/nuke">STATS</a>
            </div>
            <div class="mapholder">
              <div class="mapname">Mirage</div>
              <div class="results played">
                <div class="results-team-score">2</div>
                <div class="results-team-score">1</div>
              </div>
            </div>
            <div class="stats-content" id="123-content">
              <table class="totalstats">
                <tr class="header-row"><td class="teamName">Team A</td><td class="ratingDesc">3.0</td></tr>
                <tr><td class="player-nick">alpha</td><td class="rating">1.42</td></tr>
              </table>
              <table class="totalstats">
                <tr class="header-row"><td class="teamName">Team B</td></tr>
                <tr><td class="player-nick">bravo</td><td class="rating">0.91</td></tr>
              </table>
            </div>
            """,
            "lxml",
        )

        snapshot = HltvClient._parse_match_snapshot(page)

        self.assertEqual(snapshot["maps"][0]["stats_id"], "123")
        self.assertEqual(len(snapshot["map_ratings"]), 1)
        self.assertEqual(snapshot["map_ratings"][0]["index"], 1)
        self.assertEqual(snapshot["map_ratings"][0]["map"], "Nuke")
        self.assertEqual(snapshot["map_ratings"][0]["score"], "13:7")
        self.assertEqual(
            snapshot["map_ratings"][0]["ratings"][0]["players"][0],
            {"nickname": "alpha", "rating": "1.42"},
        )

        notice = format_map_rating(snapshot, snapshot["map_ratings"][0])
        self.assertIn("MAP 1", notice)
        self.assertIn("Nuke", notice)
        self.assertIn("Team A 13:7 Team B", notice)
        self.assertIn("alpha 1.42", notice)

    def test_live_page_uses_last_scored_map_as_current_fallback(self):
        page = BeautifulSoup(
            """
            <div class="countdown">LIVE</div>
            <div class="team1-gradient"><div class="teamName">Liquid</div></div>
            <div class="team2-gradient"><div class="teamName">Spirit</div></div>
            <div class="mapholder">
              <div class="mapname">Dust2</div>
              <div class="results played">
                <div class="results-left"><div class="results-team-score">7</div></div>
                <div class="results-right won"><div class="results-team-score">13</div></div>
              </div>
              <a class="results-stats" href="/stats/matches/mapstatsid/1/test">STATS</a>
            </div>
            <div class="mapholder">
              <div class="mapname">Anubis</div>
              <div class="results played">
                <div class="results-left"><div class="results-team-score">2</div></div>
                <div class="results-right won"><div class="results-team-score">10</div></div>
              </div>
            </div>
            """,
            "lxml",
        )

        snapshot = HltvClient._parse_match_snapshot(page)

        self.assertEqual(snapshot["maps_score"], "0:1")
        self.assertEqual(snapshot["current_map_name"], "Anubis")
        self.assertEqual(snapshot["current_score"], "2:10")
        self.assertEqual(snapshot["score_source"], "page")

    def test_live_page_does_not_advance_to_unstarted_map(self):
        page = BeautifulSoup(
            """
            <div class="countdown">LIVE</div>
            <div class="team1-gradient"><div class="teamName">SINNERS</div></div>
            <div class="team2-gradient"><div class="teamName">Rune Eaters</div></div>
            <div class="mapholder">
              <div class="mapname">Dust2</div>
              <div class="results played">
                <div class="results-left won"><div class="results-team-score">10</div></div>
                <div class="results-right"><div class="results-team-score">5</div></div>
              </div>
            </div>
            <div class="mapholder">
              <div class="mapname">Mirage</div>
              <div class="results played">
                <div class="results-left"><div class="results-team-score">-</div></div>
                <div class="results-right"><div class="results-team-score">-</div></div>
              </div>
            </div>
            """,
            "lxml",
        )

        snapshot = HltvClient._parse_match_snapshot(page)

        self.assertEqual(snapshot["maps_score"], "0:0")
        self.assertEqual(snapshot["current_map_name"], "Dust2")
        self.assertEqual(snapshot["current_score"], "10:5")
        self.assertEqual(snapshot["active_map_index"], 1)
        self.assertEqual(snapshot["score_source"], "page")

    def test_live_page_counts_completed_map_before_next_starts(self):
        page = BeautifulSoup(
            """
            <div class="countdown">LIVE</div>
            <div class="team1-gradient"><div class="teamName">INOX Division</div></div>
            <div class="team2-gradient"><div class="teamName">Falcons Force</div></div>
            <div class="mapholder">
              <div class="mapname">Cache</div>
              <div class="results played">
                <div class="results-left"><div class="results-team-score">11</div></div>
                <div class="results-right won"><div class="results-team-score">13</div></div>
              </div>
              <a class="results-stats" href="/stats/matches/mapstatsid/2/test">STATS</a>
            </div>
            <div class="mapholder">
              <div class="mapname">Inferno</div>
              <div class="results played">
                <div class="results-left"><div class="results-team-score">-</div></div>
                <div class="results-right"><div class="results-team-score">-</div></div>
              </div>
            </div>
            """,
            "lxml",
        )

        snapshot = HltvClient._parse_match_snapshot(page)

        self.assertEqual(snapshot["maps_score"], "0:1")
        self.assertEqual(snapshot["current_map_name"], "")
        self.assertEqual(snapshot["current_score"], "")
        self.assertEqual(snapshot["active_map_index"], 1)
        self.assertEqual(snapshot["score_source"], "page")

    def test_scorebot_fields_define_all_live_scores(self):
        config = {"team1_id": "10", "team2_id": "20"}
        score = {
            "wins": {"10": 1, "20": 1},
            "mapScores": {
                "1": {
                    "mapOrdinal": 1,
                    "map": "de_ancient",
                    "mapOver": True,
                    "scores": {"10": 5, "20": 2},
                },
                "2": {
                    "mapOrdinal": 2,
                    "map": "de_nuke",
                    "mapOver": True,
                    "scores": {"10": 1, "20": 7},
                },
                "3": {
                    "mapOrdinal": 3,
                    "map": "de_dust2",
                    "mapOver": False,
                    "scores": {"10": 18, "20": 17},
                },
            },
        }

        summary = HltvClient.summarize_scorebot(
            score,
            config,
            [{"map": "Ancient"}, {"map": "Nuke"}, {"map": "Dust2"}],
        )

        self.assertEqual(summary["maps_score"], "1:1")
        self.assertEqual(summary["current_map_name"], "Dust2")
        self.assertEqual(summary["current_score"], "18:17")
        self.assertEqual(summary["active_map_index"], 3)
        self.assertEqual([item["finished"] for item in summary["maps"]], [True, True, False])

    def test_scoreboard_event_overrides_legacy_current_score(self):
        score = {
            "listId": 123,
            "wins": {"10": 1, "20": 0},
            "mapScores": {
                "1": {
                    "mapOrdinal": 1,
                    "map": "de_dust2",
                    "mapOver": True,
                    "scores": {"10": 13, "20": 8},
                }
            },
            "_scoreboard": {
                "mapName": "de_nuke",
                "ctTeamId": 20,
                "tTeamId": 10,
                "ctTeamScore": 10,
                "tTeamScore": 2,
            },
            "_legacy_score_available": True,
        }

        summary = HltvClient.summarize_scorebot(
            score,
            {"team1_id": "10", "team2_id": "20"},
            [{"map": "Dust2"}, {"map": "Nuke"}],
        )

        self.assertEqual(summary["maps_score"], "1:0")
        self.assertEqual(summary["current_map_name"], "Nuke")
        self.assertEqual(summary["current_score"], "2:10")
        self.assertEqual(summary["active_map_index"], 2)
        self.assertEqual(summary["score_source"], "scoreboard")

    def test_scoreboard_only_keeps_series_score_unknown(self):
        summary = HltvClient.summarize_scorebot(
            {
                "listId": 123,
                "wins": {},
                "mapScores": {},
                "_scoreboard": {
                    "mapName": "de_nuke",
                    "ctTeamId": 10,
                    "tTeamId": 20,
                    "ctTeamScore": 3,
                    "tTeamScore": 4,
                },
                "_legacy_score_available": False,
            },
            {"team1_id": "10", "team2_id": "20"},
            [],
        )

        self.assertEqual(summary["maps_score"], "")
        self.assertEqual(summary["current_map_name"], "Nuke")
        self.assertEqual(summary["current_score"], "3:4")
        self.assertEqual(summary["active_map_index"], 1)

    def test_inactive_scoreboard_does_not_show_next_map_zero_score(self):
        summary = HltvClient.summarize_scorebot(
            {
                "listId": 123,
                "wins": {"10": 1, "20": 0},
                "mapScores": {
                    "1": {
                        "mapOrdinal": 1,
                        "map": "de_nuke",
                        "mapOver": True,
                        "scores": {"10": 16, "20": 12},
                    }
                },
                "_scoreboard": {
                    "mapName": "de_mirage",
                    "ctTeamId": 10,
                    "tTeamId": 20,
                    "ctTeamScore": 0,
                    "tTeamScore": 0,
                    "live": False,
                },
                "_legacy_score_available": True,
            },
            {"team1_id": "10", "team2_id": "20"},
            [{"map": "Nuke"}, {"map": "Mirage"}],
        )

        self.assertEqual(summary["maps_score"], "1:0")
        self.assertEqual(summary["current_score"], "")
        self.assertEqual(summary["score_source"], "scorebot")

    def test_running_first_round_starts_map_before_score_is_available(self):
        summary = HltvClient.summarize_scorebot(
            {
                "wins": {"10": 1, "20": 0},
                "mapScores": {
                    "1": {
                        "mapOrdinal": 1,
                        "map": "de_nuke",
                        "mapOver": True,
                        "scores": {"10": 13, "20": 8},
                    }
                },
                "_scoreboard": {
                    "mapName": "de_mirage",
                    "ctTeamId": 10,
                    "tTeamId": 20,
                    "live": True,
                    "currentRound": 1,
                    "currentRoundState": "started",
                    "frozen": False,
                    "roundTimeRemainingMS": 110000,
                },
            },
            {"team1_id": "10", "team2_id": "20"},
            [{"map": "Nuke"}, {"map": "Mirage"}],
        )

        self.assertEqual(summary["current_map_name"], "Mirage")
        self.assertEqual(summary["current_score"], "")
        self.assertEqual(summary["active_map_index"], 2)
        self.assertTrue(summary["round_live"])
        updated, events, _ = advance_subscription(
            {"last_map_index": 1, "last_map_name": "Nuke"}, summary
        )
        self.assertEqual([event["kind"] for event in events], ["map_started"])
        self.assertEqual(updated["last_map_index"], 2)

    def test_new_map_freezetime_waits_for_running_clock(self):
        score = {
            "wins": {"10": 1, "20": 0},
            "mapScores": {
                "1": {
                    "mapOrdinal": 1,
                    "map": "de_nuke",
                    "mapOver": True,
                    "scores": {"10": 13, "20": 8},
                }
            },
            "_scoreboard": {
                "mapName": "de_mirage",
                "ctTeamId": 10,
                "tTeamId": 20,
                "ctTeamScore": 0,
                "tTeamScore": 0,
                "live": True,
                "currentRound": 1,
                "currentRoundState": "freezetime",
                "frozen": True,
                "roundTimeRemainingMS": 0,
            },
        }
        config = {"team1_id": "10", "team2_id": "20"}
        planned = [{"map": "Nuke"}, {"map": "Mirage"}]
        waiting = HltvClient.summarize_scorebot(score, config, planned)
        updated, events, _ = advance_subscription(
            {"last_map_index": 1, "last_map_name": "Nuke"}, waiting
        )

        self.assertFalse(waiting["round_live"])
        self.assertEqual(events, [])
        self.assertTrue(updated["awaiting_map_start"])
        self.assertEqual(updated["last_map_index"], 1)

        score["_scoreboard"].update(
            {
                "currentRoundState": "started",
                "frozen": False,
                "roundTimeRemainingMS": 115000,
            }
        )
        started = HltvClient.summarize_scorebot(score, config, planned)
        advanced, events, _ = advance_subscription(updated, started)
        self.assertEqual([event["kind"] for event in events], ["map_started"])
        self.assertNotIn("awaiting_map_start", advanced)

    def test_map_over_controls_state_regardless_of_score(self):
        config = {"team1_id": "10", "team2_id": "20"}
        cases = (
            ({"mapOver": False, "scores": {"10": 13, "20": 0}}, "13:0"),
            ({"mapOver": False, "scores": {"10": 2, "20": 10}}, "2:10"),
            ({"mapOver": False, "scores": {"10": 0, "20": 2}}, "0:2"),
        )

        for current, expected in cases:
            with self.subTest(expected=expected):
                current.update({"mapOrdinal": 1, "map": "de_mirage"})
                summary = HltvClient.summarize_scorebot(
                    {"wins": {"10": 0, "20": 0}, "mapScores": {"1": current}},
                    config,
                    [{"map": "Mirage"}],
                )
                self.assertEqual(summary["current_score"], expected)
                self.assertEqual(summary["maps_score"], "0:0")

    def test_scorebot_between_maps_has_series_score_without_fake_current_map(self):
        summary = HltvClient.summarize_scorebot(
            {
                "wins": {"10": 1, "20": 0},
                "mapScores": {
                    "1": {
                        "mapOrdinal": 1,
                        "map": "de_anubis",
                        "mapOver": True,
                        "scores": {"10": 5, "20": 2},
                    }
                },
            },
            {"team1_id": "10", "team2_id": "20"},
            [{"map": "Anubis"}, {"map": "Mirage"}],
        )

        self.assertEqual(summary["maps_score"], "1:0")
        self.assertEqual(summary["current_map_name"], "")
        self.assertEqual(summary["current_score"], "")
        self.assertEqual(summary["active_map_index"], 1)

    def test_stale_completed_map_scoreboard_does_not_mask_map_break(self):
        config = {"team1_id": "8297", "team2_id": "7020"}
        summary = HltvClient.summarize_scorebot(
            {
                "wins": {"8297": 1, "7020": 1},
                "mapScores": {
                    "1": {"mapOrdinal": 1, "map": "de_ancient", "mapOver": True,
                          "scores": {"8297": 10, "7020": 13}},
                    "2": {"mapOrdinal": 2, "map": "de_dust2", "mapOver": True,
                          "scores": {"8297": 13, "7020": 9}},
                },
                "_scoreboard": {
                    "mapName": "de_dust2", "ctTeamId": 8297, "tTeamId": 7020,
                    "ctTeamScore": 13, "tTeamScore": 9, "live": True,
                    "currentRoundState": "ended", "roundTimeRemainingMS": 0,
                },
            },
            config,
            [{"map": name} for name in ("Ancient", "Dust2", "Mirage")],
        )

        self.assertEqual(summary["maps_score"], "1:1")
        self.assertEqual(summary["active_map_index"], 2)
        self.assertEqual(summary["current_map_name"], "")
        self.assertEqual(summary["current_score"], "")
        waiting, notices, _ = advance_subscription(
            {"last_map_index": 2, "last_map_name": "Dust2"}, summary,
        )
        self.assertTrue(waiting["awaiting_map_start"])
        self.assertEqual(notices, [])

    def test_map_notice_keeps_small_score_above_series_score(self):
        notice = format_map_started(
            {
                "team1": "100 Thieves",
                "team2": "Spirit",
                "current_map_name": "Mirage",
                "current_score": "0:0",
                "active_map_index": 2,
                "map_total": 3,
                "maps_score": "0:1",
            }
        )

        self.assertLess(notice.index("小局"), notice.index("大局"))

    def test_finished_ratings_wrap_two_players_per_line(self):
        notice = format_match_finished(
            {
                "team1": "100 Thieves",
                "team2": "Spirit",
                "maps_score": "1:2",
                "rating_version": "3.0",
                "ratings": [
                    {
                        "team": "Spirit",
                        "players": [
                            {"nickname": f"player{index}", "rating": "1.00"}
                            for index in range(1, 6)
                        ],
                    }
                ],
            }
        )
        rating_lines = [line for line in notice.splitlines() if line.startswith("  ")]

        self.assertEqual(len(rating_lines), 3)
        self.assertTrue(all(line.count("1.00") <= 2 for line in rating_lines))


class ScorebotSnapshotTests(unittest.IsolatedAsyncioTestCase):
    def test_scoreboard_player_stats_follow_team_ids_across_sides(self):
        stats = HltvClient._scoreboard_player_stats(
            {
                "live": True,
                "ctTeamId": 20,
                "tTeamId": 10,
                "ctTeamScore": 10,
                "tTeamScore": 9,
                "TERRORIST": [
                    {
                        "nick": "donk",
                        "score": 20,
                        "deaths": 13,
                        "assists": 3,
                        "damagePrRound": 93.55,
                        "advancedStats": {"kast": 15},
                    }
                ],
                "CT": [
                    {
                        "name": "sinnopsyy",
                        "score": 15,
                        "deaths": 13,
                        "assists": 5,
                        "damagePrRound": 99.75,
                        "advancedStats": {"kast": 15},
                    }
                ],
            },
            {"team1_id": "10", "team2_id": "20"},
        )

        self.assertEqual([team["team_id"] for team in stats], ["10", "20"])
        self.assertEqual(
            stats[0]["players"][0],
            {
                "nickname": "donk",
                "kd": "20-13",
                "diff": "+7",
                "assists": "3",
                "adr": "93.5",
                "kast": "78.9%",
            },
        )
        self.assertEqual(stats[1]["players"][0]["nickname"], "sinnopsyy")

    def test_scorebot_keeps_unstarted_planned_maps(self):
        summary = HltvClient.summarize_scorebot(
            {
                "wins": {"10": 0, "20": 0},
                "mapScores": {
                    "1": {
                        "mapOrdinal": 1,
                        "map": "de_mirage",
                        "mapOver": False,
                        "scores": {"10": 9, "20": 10},
                    }
                },
            },
            {"team1_id": "10", "team2_id": "20"},
            [{"map": "Mirage"}, {"map": "Nuke"}, {"map": "Ancient"}],
        )

        self.assertEqual([item["map"] for item in summary["maps"]], ["Mirage", "Nuke", "Ancient"])
        self.assertEqual([item["played"] for item in summary["maps"]], [True, False, False])

    def test_matches_parser_keeps_live_scorebot_team_ids(self):
        page = BeautifulSoup(
            """
            <div class="match-wrapper" data-match-id="2396288"
                 data-stars="1" live="true">
              <a href="/matches/2396288/havu-vs-bcgame">
                <div class="match-meta match-meta-live">Live</div>
                <div class="match-meta">bo3</div>
                <div class="match-event" data-event-headline="Elisa Esports"></div>
                <div class="match-teamname">HAVU</div>
                <div class="match-teamname">BC.Game</div>
                <span data-livescore-maps-won-for=""
                      data-livescore-team="7865"></span>
                <span data-livescore-maps-won-for=""
                      data-livescore-team="12878"></span>
              </a>
            </div>
            """,
            "lxml",
        )

        matches = HltvClient._parse_matches_page(page)

        self.assertEqual(len(matches), 1)
        self.assertTrue(matches[0]["live"])
        self.assertEqual(matches[0]["best_of"], "BO3")
        self.assertEqual(matches[0]["team1_id"], "7865")
        self.assertEqual(matches[0]["team2_id"], "12878")

    def test_home_live_parser_keeps_scorebot_ids_and_bo(self):
        page = BeautifulSoup(
            """
            <a class="hotmatch-box a-reset" data-livescore-match="2397001"
               href="/matches/2397001/faze-vs-spirit" title="BLAST Bounty">
              <div class="teambox match star5-filter" filteraslive="true"
                   stars="5" team1="6667" team2="4608">
                <span class="team">FaZe</span>
                <span class="team">Spirit</span>
              </div>
            </a>
            <a class="col standard-box block a-reset"
               href="/matches/2397001/faze-vs-spirit">
              <table class="match-table">
                <tr>
                  <td class="match-table-name-col">BLAST Bounty</td>
                  <td class="match-table-map-col">bo3</td>
                </tr>
                <tr>
                  <td><span class="a-default">FaZe</span></td>
                  <td><span data-livescore-team="6667"></span></td>
                </tr>
                <tr>
                  <td><span class="a-default">Spirit</span></td>
                  <td><span data-livescore-team="4608"></span></td>
                </tr>
              </table>
            </a>
            <a class="hotmatch-box a-reset" data-livescore-match="2396999"
               href="/matches/2396999/finished">
              <div class="teambox match matchover" filteraslive="true"
                   stars="1" team1="1" team2="2">
                <span class="team">Finished A</span>
                <span class="team">Finished B</span>
              </div>
            </a>
            """,
            "lxml",
        )

        matches = HltvClient._parse_home_live_matches(page)

        self.assertEqual(
            matches,
            [
                {
                    "id": "2397001",
                    "live": True,
                    "rating": 5,
                    "team1": "FaZe",
                    "team2": "Spirit",
                    "team1_id": "6667",
                    "team2_id": "4608",
                    "event": "BLAST Bounty",
                    "best_of": "BO3",
                    "unix": None,
                    "url": "https://www.hltv.org/matches/2397001/faze-vs-spirit",
                }
            ],
        )

    async def test_live_matches_uses_homepage_without_touching_matches_path(self):
        client = HltvClient(cache_ttl=0)
        fallback = [
            {
                "id": "2397001",
                "live": True,
                "rating": 5,
                "team1": "FaZe",
                "team2": "Spirit",
            }
        ]
        client._get_home_live_raw = AsyncMock(return_value=fallback)
        client._get_matches_raw = AsyncMock()

        matches = await client.get_live_matches(min_stars=3)

        self.assertEqual(matches[0]["date"], "LIVE")
        self.assertEqual(matches[0]["time"], "LIVE")
        client._get_home_live_raw.assert_awaited_once_with()
        client._get_matches_raw.assert_not_awaited()

    async def test_live_matches_falls_back_when_homepage_is_blocked(self):
        client = HltvClient(cache_ttl=0)
        fallback = [
            {
                "id": "2397001",
                "live": True,
                "rating": 5,
                "team1": "FaZe",
                "team2": "Spirit",
            }
        ]
        client._get_home_live_raw = AsyncMock(side_effect=HltvError("HTTP 403"))
        client._get_matches_raw = AsyncMock(return_value=fallback)

        matches = await client.get_live_matches()

        self.assertEqual(matches[0]["team1"], "FaZe")
        client._get_home_live_raw.assert_awaited_once_with()
        client._get_matches_raw.assert_awaited_once_with()

    async def test_non_live_match_never_becomes_live_from_stale_scorebot(self):
        client = HltvClient(cache_ttl=0)
        client._get_home_live_raw = AsyncMock(
            return_value=[
                {
                    "id": "2395931",
                    "live": False,
                    "team1": "Rune Eaters",
                    "team2": "Entropy",
                    "team1_id": "12194",
                    "team2_id": "12105",
                    "rating": 0,
                }
            ]
        )
        client._fetch_scorebot = AsyncMock()

        matches = await client.get_live_matches()

        self.assertEqual(matches, [])
        client._fetch_scorebot.assert_not_awaited()

    async def test_live_snapshot_uses_list_ids_without_detail_page(self):
        match = {
            "id": "2396288",
            "live": True,
            "url": "https://www.hltv.org/matches/2396288/havu-vs-bcgame",
            "team1": "HAVU",
            "team2": "BC.Game",
            "team1_id": "7865",
            "team2_id": "12878",
            "event": "Elisa Esports BreakOut Series 1",
        }
        score = {
            "listId": 2396288,
            "wins": {},
            "mapScores": {
                "1": {
                    "mapOrdinal": 1,
                    "map": "de_mirage",
                    "mapOver": False,
                    "scores": {"7865": 7, "12878": 11},
                }
            },
        }
        client = HltvClient(cache_ttl=0)
        client._fetch_raw = AsyncMock(side_effect=HltvError("HTTP 403"))
        client._fetch_scorebot = AsyncMock(return_value=score)

        snapshot = await client.get_live_snapshot(match)

        self.assertEqual(snapshot["team1"], "HAVU")
        self.assertEqual(snapshot["team2"], "BC.Game")
        self.assertEqual(snapshot["maps_score"], "0:0")
        self.assertEqual(snapshot["current_map_name"], "Mirage")
        self.assertEqual(snapshot["current_score"], "7:11")
        self.assertEqual(snapshot["score_source"], "scorebot")
        client._fetch_raw.assert_not_awaited()
        config = client._fetch_scorebot.await_args.args[0]
        self.assertEqual(config["list_id"], "2396288")
        self.assertEqual(config["team1_id"], "7865")
        self.assertEqual(config["team2_id"], "12878")

    async def test_scorebot_tries_direct_after_configured_proxy(self):
        score = {"listId": 2395961, "mapScores": {}, "wins": {}}
        client = HltvClient(
            proxy_list=["http://127.0.0.1:7890"], cache_ttl=0
        )
        with patch.object(
            client, "_fetch_scorebot_sync", side_effect=[None, score]
        ) as fetch:
            result = await client._fetch_scorebot(
                {
                    "url": "https://scorebot-lb.hltv.org",
                    "list_id": "2395961",
                    "team1_id": "10577",
                    "team2_id": "12194",
                }
            )

        self.assertEqual(result, score)
        self.assertEqual(
            [item.kwargs["proxy"] for item in fetch.call_args_list],
            ["http://127.0.0.1:7890", None],
        )

    async def test_match_snapshot_uses_scorebot_instead_of_static_map_cards(self):
        page = BeautifulSoup(
            """
            <div class="countdown">LIVE</div>
            <div class="team1-gradient"><div class="teamName">Team A</div></div>
            <div class="team2-gradient"><div class="teamName">Team B</div></div>
            <div class="mapholder">
              <div class="mapname">Ancient</div>
              <div class="results played">
                <div class="results-left won"><div class="results-team-score">99</div></div>
                <div class="results-right lost"><div class="results-team-score">1</div></div>
              </div>
            </div>
            <div class="mapholder">
              <div class="mapname">Nuke</div>
              <div class="results played">
                <div class="results-left tie"><div class="results-team-score">-</div></div>
                <div class="results-right tie"><div class="results-team-score">-</div></div>
              </div>
            </div>
            <div id="scoreboardElement"
                 data-scorebot-url="https://scorebot-lb.hltv.org"
                 data-scorebot-id="123"
                 data-team1-id="10"
                 data-team2-id="20"></div>
            """,
            "lxml",
        )
        score = {
            "listId": 123,
            "wins": {"10": 0, "20": 1},
            "mapScores": {
                "1": {
                    "mapOrdinal": 1,
                    "map": "de_ancient",
                    "mapOver": True,
                    "scores": {"10": 7, "20": 13},
                },
                "2": {
                    "mapOrdinal": 2,
                    "map": "de_nuke",
                    "mapOver": False,
                    "scores": {"10": 4, "20": 6},
                },
            },
        }
        client = HltvClient(cache_ttl=0)
        client._fetch_raw = AsyncMock(return_value=page)
        client._fetch_scorebot = AsyncMock(return_value=score)

        snapshot = await client.get_match_snapshot(
            "123", "https://www.hltv.org/matches/123/test"
        )

        self.assertEqual(snapshot["score_source"], "scorebot")
        self.assertEqual(snapshot["maps_score"], "0:1")
        self.assertEqual(snapshot["current_map_name"], "Nuke")
        self.assertEqual(snapshot["current_score"], "4:6")
        self.assertNotIn("99", str(snapshot))

    def test_scorebot_config_uses_last_supported_url(self):
        page = BeautifulSoup(
            """
            <div id="scoreboardElement"
                 data-scorebot-url="https://scorebot-secure.hltv.org,https://scorebot-lb.hltv.org/"
                 data-scorebot-id="123"
                 data-team1-id="10"
                 data-team2-id="20"></div>
            """,
            "lxml",
        )

        config = HltvClient._parse_scorebot_config(page)

        self.assertEqual(config["url"], "https://scorebot-lb.hltv.org")

    async def test_scorebot_dependency_failure_keeps_page_scores(self):
        page = BeautifulSoup(
            """
            <div class="countdown">LIVE</div>
            <div class="team1-gradient"><div class="teamName">Liquid</div></div>
            <div class="team2-gradient"><div class="teamName">Spirit</div></div>
            <div class="mapholder">
              <div class="mapname">Dust2</div>
              <div class="results played">
                <div class="results-left"><div class="results-team-score">7</div></div>
                <div class="results-right won"><div class="results-team-score">13</div></div>
              </div>
              <a class="results-stats" href="/stats/matches/mapstatsid/1/test">STATS</a>
            </div>
            <div class="mapholder">
              <div class="mapname">Anubis</div>
              <div class="results played">
                <div class="results-left"><div class="results-team-score">2</div></div>
                <div class="results-right won"><div class="results-team-score">10</div></div>
              </div>
            </div>
            <div id="scoreboardElement"
                 data-scorebot-url="https://scorebot-lb.hltv.org"
                 data-scorebot-id="123"
                 data-team1-id="10"
                 data-team2-id="20"></div>
            """,
            "lxml",
        )
        client = HltvClient(cache_ttl=0)
        client._fetch_raw = AsyncMock(return_value=page)

        with patch("core.client.CurlSession", None), patch(
            "core.client.logger.warning"
        ) as warning:
            snapshot = await client.get_match_snapshot(
                "123", "https://www.hltv.org/matches/123/test"
            )

        self.assertEqual(snapshot["maps_score"], "0:1")
        self.assertEqual(snapshot["current_score"], "2:10")
        self.assertEqual(snapshot["score_source"], "page")
        self.assertIn("curl_cffi", warning.call_args.args[0])

    async def test_scorebot_websocket_returns_score_and_scoreboard(self):
        config = {
            "url": "https://scorebot-lb.hltv.org",
            "list_id": "123",
            "team1_id": "10",
            "team2_id": "20",
        }
        score = {
            "listId": 123,
            "wins": {"10": 1, "20": 0},
            "mapScores": {},
        }
        scoreboard = {
            "mapName": "de_nuke",
            "ctTeamId": 10,
            "tTeamId": 20,
            "ctTeamScore": 3,
            "tTeamScore": 4,
        }
        messages = [
            b'0{"sid":"session-1","upgrades":[],"pingInterval":25000,'
            b'"pingTimeout":60000}',
            b"40",
            (
                "42"
                + json.dumps(["scoreboard", scoreboard], separators=(",", ":"))
            ).encode(),
            ("42" + json.dumps(["score", score], separators=(",", ":"))).encode(),
        ]

        class FakeFrame:
            bytesleft = 0
            flags = 1

        class FakeWebSocket:
            def __init__(self):
                self.sent = []
                self.closed = False

            def recv_fragment(self):
                return messages.pop(0), FakeFrame()

            def send(self, payload, flags):
                self.sent.append((payload, flags))

            def close(self):
                self.closed = True

        class FakeSession:
            instance = None

            def __init__(self, **kwargs):
                self.options = kwargs
                self.websocket = FakeWebSocket()
                self.connection = None
                self.closed = False
                FakeSession.instance = self

            def ws_connect(self, url, **kwargs):
                self.connection = (url, kwargs)
                return self.websocket

            def close(self):
                self.closed = True

        with patch("core.client.CurlSession", FakeSession):
            result = await asyncio.to_thread(
                HltvClient._fetch_scorebot_sync,
                config,
                proxy=None,
                timeout=10,
            )

        self.assertEqual(result["listId"], 123)
        self.assertEqual(result["_scoreboard"], scoreboard)
        self.assertTrue(result["_legacy_score_available"])
        self.assertIn("transport=websocket", FakeSession.instance.connection[0])
        sent = [payload for payload, _flags in FakeSession.instance.websocket.sent]
        self.assertEqual(sent[0], "40")
        self.assertIn("readyForScores", sent[1])
        self.assertIn("readyForMatch", sent[2])
        self.assertTrue(FakeSession.instance.websocket.closed)
        self.assertTrue(FakeSession.instance.closed)

    async def test_scorebot_rejection_does_not_open_another_connection(self):
        client = HltvClient(proxy_list=["http://proxy.test:8080"])
        config = {"list_id": "123"}
        with patch.object(
            client, "_fetch_scorebot_sync", side_effect=OSError("WebSocket upgrade: HTTP 429")
        ) as connect:
            self.assertIsNone(await client._fetch_scorebot(config))
            self.assertIsNone(await client.wait_for_map_opening({"_opening_config": config}, 0))
            self.assertIsNone(await client._fetch_scorebot(config))
            self.assertEqual(connect.call_count, 1)

    async def test_scheduled_page_prepares_opening_without_requesting_a_score(self):
        client = HltvClient()
        client._fetch_raw = AsyncMock(return_value=BeautifulSoup(
            '<div class="team1-gradient"><a href="/team/10/faze">FaZe</a></div>'
            '<div class="team2-gradient"><a href="/team/20/navi">NAVI</a></div>',
            "html.parser",
        ))
        client._fetch_scorebot = AsyncMock()
        snapshot = await client.get_match_snapshot("123", "https://www.hltv.org/matches/123/test", watch=True)
        self.assertEqual(snapshot["_opening_config"]["team1_id"], "10")
        self.assertEqual(snapshot["_opening_config"]["team2_id"], "20")
        client._fetch_scorebot.assert_not_awaited()

    async def test_opening_feed_emits_on_first_running_frame_not_first_point(self):
        client = HltvClient()
        config = {
            "url": "https://scorebot-lb.hltv.org", "list_id": "123",
            "team1_id": "10", "team2_id": "20",
        }
        board = {
            "mapName": "de_mirage", "ctTeamId": 10, "tTeamId": 20,
            "ctTeamScore": 0, "tTeamScore": 0, "currentRound": 1,
            "roundTimeRemainingMS": 111000,
        }
        def start_frame(**fields):
            return "42" + json.dumps(["scoreboard", {**board, **fields}])

        ws = types.SimpleNamespace(
            recv_str=AsyncMock(side_effect=[
                '0{"pingInterval":25000,"pingTimeout":60000}', "40",
                "42" + json.dumps(["log", json.dumps({"log": [{"MatchStarted": {"map": "de_mirage"}}]})]),
                start_frame(mapName="de_nuke", live=True, currentRoundState="started", frozen=False),
                start_frame(live=False, currentRoundState="warmup", frozen=False),
                start_frame(live=True, currentRoundState="freezetime", frozen=True),
                start_frame(live=True, currentRoundState="started", frozen=True),
                start_frame(live=True, currentRoundState="started", frozen=False),
            ]),
            send_str=AsyncMock(),
        )

        @asynccontextmanager
        async def ws_connect(*_args, **_kwargs):
            yield ws

        @asynccontextmanager
        async def session(*_args, **_kwargs):
            yield types.SimpleNamespace(ws_connect=ws_connect)

        with patch("core.client.CurlAsyncSession", session):
            result = await client.wait_for_map_opening(
                {"_opening_config": config, "maps": [{"map": "Nuke"}, {"map": "Mirage"}],
                 "maps_score": "1:0"}, 1
            )

        self.assertEqual(ws.recv_str.await_count, 8)
        self.assertEqual(result["current_score"], "0:0")
        self.assertEqual(result["active_map_index"], 2)
        self.assertEqual(result["maps_score"], "1:0")
        self.assertTrue(result["round_live"])

    async def test_official_round_start_log_alerts_at_zero_with_stale_live_flag(self):
        client = HltvClient()
        config = {
            "url": "https://scorebot-lb.hltv.org", "list_id": "2400792",
            "team1_id": "8297", "team2_id": "7020",
        }

        def event(name, body):
            return "42" + json.dumps([name, body])

        def log(*entries):
            return event("log", json.dumps({"log": entries}))

        historical_round = {"RoundStart": {"time": 1797030899000}}
        history = log(
            {"MatchStarted": {"map": "de_mirage", "time": 1797031421000}},
            historical_round,
            {"MatchStarted": {"map": "de_dust2", "time": 1797030898000}},
        )
        legacy = {
            "listId": 2400792, "wins": {"8297": 1, "7020": 1},
            "mapScores": {
                "1": {"mapOrdinal": 1, "map": "de_ancient", "mapOver": True,
                      "scores": {"8297": 10, "7020": 13}},
                "2": {"mapOrdinal": 2, "map": "de_dust2", "mapOver": True,
                      "scores": {"8297": 13, "7020": 9}},
            },
        }
        board = {
            "mapName": "de_mirage", "ctTeamId": 8297, "tTeamId": 7020,
            "ctTeamScore": 0, "tTeamScore": 0, "currentRound": 1,
            "currentRoundState": "started", "live": False, "frozen": False,
            "roundTimeRemainingMS": 112000,
        }
        map_start = {"MatchStarted": {"map": "de_mirage", "time": 1797031647000}}
        round_start = {"RoundStart": {"time": 1797031667000}}
        source_frames = [event("score", legacy), event("scoreboard", board)]
        cases = (
            ([history, history, *source_frames, log(map_start), log(historical_round)], log(round_start)),
            ([log(), *source_frames], log(round_start, map_start)),
        )
        ws = types.SimpleNamespace(recv_str=AsyncMock(), send_str=AsyncMock())

        @asynccontextmanager
        async def ws_connect(*_args, **_kwargs):
            yield ws

        @asynccontextmanager
        async def session(*_args, **_kwargs):
            yield types.SimpleNamespace(ws_connect=ws_connect)

        snapshot = {
            "_opening_config": config, "status": "live", "maps_score": "1:1",
            "active_map_index": 2,
            "maps": [{"map": name} for name in ("Ancient", "Dust2", "Mirage")],
        }
        for before_pistol, opening in cases:
            with self.subTest(history=before_pistol[0]):
                ws.recv_str.reset_mock()
                ws.recv_str.side_effect = [
                    '0{"pingInterval":25000,"pingTimeout":60000}', "40",
                    *before_pistol, opening,
                    log({"RoundEnd": {"time": 1797031775000,
                                      "counterTerroristScore": 1, "terroristScore": 0}}),
                    OSError("connection closed after first point"),
                ]
                with (
                    patch("core.client.CurlAsyncSession", session),
                    patch("core.client.time.time", return_value=1797031667),
                ):
                    result = await client.wait_for_map_opening(snapshot, 2)

                self.assertEqual(ws.recv_str.await_count, len(before_pistol) + 3)
                self.assertEqual(result["active_map_index"], 3)
                self.assertEqual(result["current_map_name"], "Mirage")
                self.assertEqual(result["current_score"], "0:0")
                self.assertEqual(result["maps_score"], "1:1")
                _, notices, _ = advance_subscription(
                    {"last_map_index": 2, "last_map_name": "Dust2"}, result,
                )
                self.assertEqual([notice["kind"] for notice in notices], ["map_started"])


class LiveSubscriptionTests(unittest.TestCase):
    def test_plugin_data_dir_prefers_astrbot_data_path(self):
        astrbot_core = types.ModuleType("astrbot.core")
        astrbot_utils = types.ModuleType("astrbot.core.utils")
        astrbot_path = types.ModuleType("astrbot.core.utils.astrbot_path")
        astrbot_path.get_astrbot_data_path = lambda: "/AstrBot/data"
        with patch.dict(
            sys.modules,
            {
                "astrbot.core": astrbot_core,
                "astrbot.core.utils": astrbot_utils,
                "astrbot.core.utils.astrbot_path": astrbot_path,
            },
        ):
            self.assertEqual(
                plugin_data_dir(),
                Path("/AstrBot/data/plugin_data/astrbot_plugin_hltv"),
            )

        with patch.dict(os.environ, {"ASTRBOT_ROOT": "/AstrBot"}):
            self.assertEqual(
                plugin_data_dir(),
                Path("/AstrBot/data/plugin_data/astrbot_plugin_hltv"),
            )

    def test_plugin_data_paths_use_astrbot_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with (
                patch("core.storage.plugin_data_dir", return_value=root),
                patch("core.subscriptions.plugin_data_dir", return_value=root),
            ):
                from core import subscriptions

                self.assertEqual(
                    subscriptions.default_subscription_path(),
                    root / "live_subscriptions.json",
                )
                self.assertEqual(
                    subscriptions.default_spoiler_delay_path(),
                    root / "spoiler_delays.json",
                )
            self.assertEqual(
                plugin_data_dir().parts[-2:],
                ("plugin_data", "astrbot_plugin_hltv"),
            )
            self.assertEqual(
                DEFAULT_OUTPUT_DIR.parts[-3:],
                ("plugin_data", "astrbot_plugin_hltv", "cards"),
            )

    def test_legacy_data_is_copied_without_overwrite_or_deletion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            legacy = root / "legacy"
            canonical = root / "canonical"
            (legacy / "cards").mkdir(parents=True)
            (legacy / "media").mkdir()
            (legacy / "live_subscriptions.json").write_text("old", encoding="utf-8")
            (legacy / "cards" / "card.png").write_bytes(b"old-card")
            (legacy / "media" / "icon.png").write_bytes(b"old-icon")
            (canonical / "cards").mkdir(parents=True)
            (canonical / "live_subscriptions.json").write_text("new", encoding="utf-8")
            (canonical / "cards" / "card.png").write_bytes(b"new-card")

            with (
                patch("core.storage.legacy_data_dir", return_value=legacy),
                patch("core.storage.plugin_data_dir", return_value=canonical),
            ):
                self.assertTrue(migrate_legacy_data())

            self.assertEqual(
                (canonical / "live_subscriptions.json").read_text(encoding="utf-8"),
                "new",
            )
            self.assertEqual(
                (canonical / "cards" / "card.png").read_bytes(),
                b"new-card",
            )
            self.assertEqual(
                (canonical / "media" / "icon.png").read_bytes(),
                b"old-icon",
            )
            self.assertTrue((legacy / "live_subscriptions.json").exists())

    def test_spoiler_delay_is_persistent_global_and_event_scoped(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "spoiler-delays.json"
            first = SpoilerDelayStore(path)
            self.assertEqual(first.adjust_extra_minutes("EWC 2026", 0.5), 0.5)
            self.assertEqual(first.adjust_extra_minutes("EWC 2026", 20), 20.5)

            second = SpoilerDelayStore(path)
            self.assertEqual(second.get_extra_minutes("EWC 2026"), 20.5)
            self.assertEqual(second.get_extra_minutes("EWC 2027"), 0)
            self.assertEqual(second.adjust_extra_minutes("EWC 2026", -2), 18.5)
            self.assertEqual(second.adjust_extra_minutes("EWC 2026", -100), 0)

    def test_map_rating_waits_for_configured_delay(self):
        subscription = {"last_map_index": 1, "sent_map_ratings": []}
        snapshot = {
            "status": "live",
            "best_of": "BO3",
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "ratings": [{"team": "A", "players": []}],
                }
            ],
        }

        waiting, events, finished = advance_subscription(
            subscription, snapshot, now=100, rating_delay_seconds=60
        )
        self.assertEqual(events, [])
        self.assertFalse(finished)
        waiting, events, _ = advance_subscription(
            waiting, snapshot, now=159, rating_delay_seconds=60
        )
        self.assertEqual(events, [])
        updated, events, _ = advance_subscription(
            waiting, snapshot, now=160, rating_delay_seconds=60
        )
        self.assertEqual([event["kind"] for event in events], ["map_finished"])
        self.assertEqual(updated["sent_map_ratings"], [1])

    def test_final_map_and_match_rating_share_the_same_delay_timer(self):
        subscription = {"last_map_index": 3, "sent_map_ratings": [1, 2]}
        snapshot = {
            "status": "finished",
            "best_of": "BO3",
            "maps": [
                {"ordinal": 1, "finished": True},
                {"ordinal": 2, "finished": True},
                {"ordinal": 3, "finished": True},
            ],
            "map_ratings": [
                {
                    "index": 3,
                    "map": "Ancient",
                    "ratings": [{"team": "A", "players": []}],
                }
            ],
            "ratings": [{"team": "A", "players": [{"nickname": "alpha"}]}],
        }

        waiting, events, finished = advance_subscription(
            subscription, snapshot, now=100, rating_delay_seconds=1260
        )
        self.assertEqual(events, [])
        self.assertFalse(finished)
        waiting, events, finished = advance_subscription(
            waiting, snapshot, now=1359, rating_delay_seconds=1260
        )
        self.assertEqual(events, [])
        self.assertFalse(finished)
        _, events, finished = advance_subscription(
            waiting, snapshot, now=1360, rating_delay_seconds=1260
        )
        self.assertEqual(
            [event["kind"] for event in events],
            ["map_finished", "match_finished"],
        )
        self.assertTrue(finished)

    def test_bo1_waits_then_emits_only_one_rating(self):
        subscription = {"last_map_index": 1, "sent_map_ratings": []}
        snapshot = {
            "status": "finished",
            "best_of": "BO1",
            "maps": [{"ordinal": 1, "finished": True}],
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "ratings": [{"team": "A", "players": []}],
                }
            ],
            "ratings": [{"team": "A", "players": []}],
        }

        waiting, events, finished = advance_subscription(
            subscription, snapshot, now=100, rating_delay_seconds=60
        )
        self.assertEqual(events, [])
        self.assertFalse(finished)
        updated, events, finished = advance_subscription(
            waiting, snapshot, now=160, rating_delay_seconds=60
        )
        self.assertEqual([event["kind"] for event in events], ["map_finished"])
        self.assertTrue(finished)
        _, repeated, finished = advance_subscription(
            updated, snapshot, now=161, rating_delay_seconds=60
        )
        self.assertEqual(repeated, [])
        self.assertTrue(finished)

    def test_store_is_persistent_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "subscriptions.json"
            store = LiveSubscriptionStore(path)
            match = {"id": "123", "url": "/matches/123/test", "team1": "100T", "team2": "Spirit"}
            snapshot = {"active_map_index": 1, "current_map_name": "Anubis"}

            self.assertTrue(
                store.add(
                    match,
                    snapshot,
                    umo="group:1",
                    user_id="42",
                    user_name="Chiaki",
                )
            )
            self.assertFalse(
                store.add(
                    match,
                    snapshot,
                    umo="group:1",
                    user_id="42",
                    user_name="Chiaki",
                )
            )
            self.assertEqual(len(LiveSubscriptionStore(path).all()), 1)
            self.assertTrue(store.contains(store.all()[0]))

    def test_store_marks_existing_map_ratings_as_seen(self):
        with tempfile.TemporaryDirectory() as temp:
            store = LiveSubscriptionStore(Path(temp) / "subscriptions.json")
            store.add(
                {"id": "123", "url": "/matches/123/test"},
                {
                    "active_map_index": 2,
                    "current_map_name": "Mirage",
                    "map_ratings": [{"index": 1, "map": "Nuke"}],
                },
                umo="group:1",
                user_id="42",
                user_name="Chiaki",
            )

            self.assertEqual(store.all()[0]["sent_map_ratings"], [1])

    def test_store_can_persist_a_match_waiting_to_start(self):
        with tempfile.TemporaryDirectory() as temp:
            store = LiveSubscriptionStore(Path(temp) / "subscriptions.json")
            store.add(
                {
                    "id": "456",
                    "url": "/matches/456/test",
                    "team1": "NAVI",
                    "team2": "Vitality",
                    "unix": 1234567890,
                },
                None,
                umo="group:1",
                user_id="42",
                user_name="Chiaki",
                pending_start=True,
            )

            item = LiveSubscriptionStore(store.path).all()[0]
            self.assertTrue(item["pending_start"])
            self.assertEqual(item["start_unix"], 1234567890)
            self.assertEqual(item["last_map_index"], 0)

    def test_live_subscription_during_map_warmup_notifies_at_pistol_start(self):
        match = {"id": "123", "url": "/matches/123/test", "live": True}
        for index, name in ((1, "Cache"), (2, "Mirage")):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as temp:
                warmup = {
                    "status": "live",
                    "active_map_index": index,
                    "current_map_name": name,
                    "current_score": "0:0",
                    "round_live": False,
                }
                path = Path(temp) / "subscriptions.json"
                LiveSubscriptionStore(path).add(
                    match, warmup, umo="group:1", user_id="42", user_name="Chiaki"
                )
                waiting = LiveSubscriptionStore(path).all()[0]
                waiting, events, _ = advance_subscription(waiting, warmup)
                self.assertEqual(events, [])

                started = {**warmup, "round_live": True}
                updated, events, _ = advance_subscription(waiting, started)
                self.assertEqual([item["kind"] for item in events], ["map_started"])
                _, events, _ = advance_subscription(updated, started)
                self.assertEqual(events, [])

    def test_start_notice_recovers_when_polling_between_rounds(self):
        between_rounds = {
            "status": "live",
            "active_map_index": 1,
            "current_map_name": "Cache",
            "current_score": "1:0",
            "round_live": False,
        }
        waiting = {"pending_start": True, "last_map_index": 0}
        _, events, _ = advance_subscription(waiting, between_rounds)
        self.assertEqual([item["kind"] for item in events], ["map_started"])

        second_map = {
            **between_rounds, "active_map_index": 2, "current_map_name": "Mirage"
        }
        watching = {"last_map_index": 1, "last_map_name": "Cache"}
        updated, events, _ = advance_subscription(watching, second_map)
        self.assertEqual([item["kind"] for item in events], ["map_started"])
        _, events, _ = advance_subscription(updated, second_map)
        self.assertEqual(events, [])

    def test_finished_map_with_more_maps_waits_and_stale_frames_do_not_renotify(self):
        sub = {"last_map_index": 1, "last_map_name": "Nuke"}
        between = {
            "status": "live", "best_of": "BO3", "maps_score": "1:0",
            "active_map_index": 1, "current_map_name": "", "map_total": 3,
            "maps": [{"map": "Nuke", "finished": True}, {"map": "Mirage"}, {"map": "Cache"}],
        }
        sub, notices, _ = advance_subscription(sub, between)
        self.assertTrue(sub["awaiting_map_start"])
        self.assertEqual(notices, [])
        opening = {**between, "active_map_index": 2, "current_map_name": "Mirage",
                   "current_score": "0:0", "round_live": True}
        sub, notices, _ = advance_subscription(sub, opening)
        self.assertEqual([notice["kind"] for notice in notices], ["map_started"])
        stale = {**between, "current_map_name": "Nuke", "current_score": "13:8"}
        sub, notices, _ = advance_subscription(sub, stale)
        self.assertEqual(notices, [])
        self.assertEqual(sub["last_map_name"], "Mirage")

    def test_pending_match_notifies_once_when_first_map_really_starts(self):
        subscription = {
            "pending_start": True,
            "last_map_index": 0,
            "last_map_name": "",
        }
        before = {
            "status": "live",
            "active_map_index": 0,
            "current_map_name": "",
            "current_score": "",
        }
        waiting, events, _ = advance_subscription(subscription, before, now=100)
        self.assertEqual(events, [])

        freeze_time = {
            **before,
            "active_map_index": 1,
            "current_map_name": "Mirage",
            "current_score": "0:0",
            "round_live": False,
        }
        waiting, events, _ = advance_subscription(waiting, freeze_time, now=101)
        self.assertEqual(events, [])
        self.assertTrue(waiting["awaiting_map_start"])

        running = {**freeze_time, "round_live": True}
        started, events, _ = advance_subscription(waiting, running, now=102)
        self.assertEqual([event["kind"] for event in events], ["map_started"])
        self.assertNotIn("pending_start", started)
        self.assertNotIn("awaiting_map_start", started)
        self.assertEqual(started["last_map_index"], 1)
        _, repeated, _ = advance_subscription(started, running, now=103)
        self.assertEqual(repeated, [])

    def test_pending_match_page_fallback_waits_until_score_moves(self):
        subscription = {"pending_start": True, "last_map_index": 0}
        snapshot = {
            "status": "live",
            "active_map_index": 1,
            "current_map_name": "Ancient",
            "current_score": "0:0",
        }

        waiting, events, _ = advance_subscription(subscription, snapshot, now=100)
        self.assertEqual(events, [])
        snapshot["current_score"] = "1:0"
        _, events, _ = advance_subscription(waiting, snapshot, now=101)
        self.assertEqual([event["kind"] for event in events], ["map_started"])

    def test_map_transition_notifies_only_once(self):
        subscription = {"last_map_index": 1, "last_map_name": "Anubis"}
        snapshot = {"status": "live", "active_map_index": 2, "current_map_name": "Mirage"}

        updated, events, finished = advance_subscription(subscription, snapshot)
        self.assertEqual([event["kind"] for event in events], ["map_started"])
        self.assertFalse(finished)
        _, repeated, _ = advance_subscription(updated, snapshot)
        self.assertEqual(repeated, [])

    def test_completed_map_rating_notifies_only_once(self):
        subscription = {"last_map_index": 1, "sent_map_ratings": []}
        snapshot = {
            "status": "live",
            "best_of": "BO3",
            "active_map_index": 1,
            "current_map_name": "Nuke",
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "ratings": [{"team": "Team A", "players": []}],
                }
            ],
        }

        updated, events, finished = advance_subscription(subscription, snapshot)

        self.assertEqual([event["kind"] for event in events], ["map_finished"])
        self.assertEqual(events[0]["map"]["map"], "Nuke")
        self.assertEqual(updated["sent_map_ratings"], [1])
        self.assertFalse(finished)
        _, repeated, _ = advance_subscription(updated, snapshot)
        self.assertEqual(repeated, [])

    def test_finished_match_waits_for_rating_then_completes(self):
        subscription = {"last_map_index": 3}
        snapshot = {"status": "finished", "ratings": []}

        waiting, events, finished = advance_subscription(subscription, snapshot, now=100)
        self.assertEqual(events, [])
        self.assertFalse(finished)
        resumed, _, _ = advance_subscription(
            waiting, {"status": "live", "active_map_index": 3}, now=101
        )
        self.assertNotIn("finished_seen_at", resumed)
        _, events, finished = advance_subscription(waiting, snapshot, now=279)
        self.assertEqual(events, [])
        self.assertFalse(finished)
        _, events, finished = advance_subscription(waiting, snapshot, now=280)
        self.assertEqual([event["kind"] for event in events], ["match_finished"])
        self.assertTrue(finished)

        rated = {
            "status": "finished",
            "ratings": [
                {
                    "team": "Spirit",
                    "players": [{"nickname": "donk", "rating": "1.61"}],
                }
            ],
        }
        _, events, finished = advance_subscription(subscription, rated, now=100)
        self.assertEqual([event["kind"] for event in events], ["match_finished"])
        self.assertTrue(finished)

    def test_final_map_rating_and_match_rating_are_both_emitted(self):
        subscription = {"last_map_index": 3, "sent_map_ratings": [1, 2]}
        snapshot = {
            "status": "finished",
            "best_of": "BO3",
            "map_ratings": [
                {"index": 1, "map": "Nuke", "ratings": []},
                {"index": 2, "map": "Mirage", "ratings": []},
                {
                    "index": 3,
                    "map": "Ancient",
                    "ratings": [{"team": "A", "players": []}],
                },
            ],
            "ratings": [
                {
                    "team": "A",
                    "players": [{"nickname": "alpha", "rating": "1.20"}],
                }
            ],
        }

        updated, events, finished = advance_subscription(subscription, snapshot, now=100)

        self.assertEqual(
            [event["kind"] for event in events],
            ["map_finished", "match_finished"],
        )
        self.assertEqual(updated["sent_map_ratings"], [1, 2, 3])
        self.assertTrue(finished)

    def test_bo1_emits_only_one_rating_event(self):
        subscription = {"last_map_index": 1, "sent_map_ratings": []}
        snapshot = {
            "status": "finished",
            "best_of": "BO1",
            "maps": [{"ordinal": 1, "finished": True}],
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "ratings": [{"team": "A", "players": [{"nickname": "alpha"}]}],
                }
            ],
            "ratings": [
                {"team": "A", "players": [{"nickname": "alpha", "rating": "1.20"}]}
            ],
        }

        updated, events, finished = advance_subscription(subscription, snapshot)

        self.assertEqual([event["kind"] for event in events], ["map_finished"])
        self.assertTrue(updated["bo1_rating_sent"])
        self.assertTrue(finished)

    def test_bo1_does_not_repeat_rating_when_finish_status_arrives_later(self):
        subscription = {"last_map_index": 1, "sent_map_ratings": []}
        map_rated = {
            "status": "live",
            "best_of": "BO1",
            "active_map_index": 1,
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "ratings": [{"team": "A", "players": [{"nickname": "alpha"}]}],
                }
            ],
        }
        updated, events, finished = advance_subscription(subscription, map_rated)
        self.assertEqual([event["kind"] for event in events], ["map_finished"])
        self.assertFalse(finished)

        completed = {
            **map_rated,
            "status": "finished",
            "maps": [{"ordinal": 1, "finished": True}],
            "ratings": [{"team": "A", "players": [{"nickname": "alpha"}]}],
        }
        _, events, finished = advance_subscription(updated, completed)

        self.assertEqual(events, [])
        self.assertTrue(finished)

    def test_final_map_rating_can_arrive_after_match_rating(self):
        subscription = {"last_map_index": 3, "sent_map_ratings": [1, 2]}
        total_snapshot = {
            "status": "finished",
            "maps": [
                {"finished": True},
                {"finished": True},
                {"finished": True},
            ],
            "map_ratings": [],
            "ratings": [{"team": "A", "players": [{"nickname": "alpha"}]}],
        }

        waiting, events, finished = advance_subscription(
            subscription, total_snapshot, now=100
        )
        self.assertEqual(events, [])
        self.assertFalse(finished)
        self.assertEqual(waiting["finished_seen_at"], 100)

        final_map_snapshot = {
            **total_snapshot,
            "map_ratings": [
                {
                    "index": 3,
                    "map": "Ancient",
                    "ratings": [{"team": "A", "players": []}],
                }
            ],
        }
        updated, events, finished = advance_subscription(
            waiting, final_map_snapshot, now=101
        )
        self.assertEqual(
            [event["kind"] for event in events], ["map_finished", "match_finished"]
        )
        self.assertEqual(updated["sent_map_ratings"], [1, 2, 3])
        self.assertNotIn("finished_seen_at", updated)
        self.assertTrue(finished)


class TeamTests(unittest.IsolatedAsyncioTestCase):
    async def test_100t_alias_selects_current_ranked_team(self):
        client = HltvClient(cache_ttl=0)
        selected = {}

        async def top_teams(max_teams=50):
            return [
                {"id": "999", "title": "100 Thieves Academy"},
                {"id": "777", "title": "100 Thieves"},
            ]

        async def details(team_id, title):
            selected.update({"id": team_id, "title": title})
            return selected

        client.get_top_teams = top_teams
        client.get_team_details = details

        team = await client.find_team("100t")

        self.assertEqual(team, {"id": "777", "title": "100 Thieves"})

    async def test_common_short_and_chinese_names_match_ranked_teams(self):
        teams = [
            {"id": str(index), "title": title}
            for index, title in enumerate(
                [
                    "Natus Vincere",
                    "fnatic",
                    "Ninjas in Pyjamas",
                    "Vitality",
                    "Spirit",
                    "Falcons",
                    "Astralis",
                    "Liquid",
                    "MOUZ",
                    "The MongolZ",
                    "Virtus.pro",
                    "Complexity",
                    "Eternal Fire",
                    "Rare Atom",
                    "TYLOO",
                    "Lynn Vision",
                ],
                start=1,
            )
        ]
        client = HltvClient(cache_ttl=0)
        client.get_top_teams = AsyncMock(return_value=teams)
        client.get_team_details = AsyncMock(
            side_effect=lambda team_id, title: {"id": team_id, "title": title}
        )
        cases = {
            "NAVI": "Natus Vincere",
            "FNC": "fnatic",
            "NIP": "Ninjas in Pyjamas",
            "蜜蜂": "Vitality",
            "绿龙": "Spirit",
            "猎鹰": "Falcons",
            "A队": "Astralis",
            "液体": "Liquid",
            "鼠队": "MOUZ",
            "蒙古": "The MongolZ",
            "VP": "Virtus.pro",
            "COL": "Complexity",
            "EF": "Eternal Fire",
            "RA": "Rare Atom",
            "天禄": "TYLOO",
            "LVG": "Lynn Vision",
        }

        for alias, expected in cases.items():
            with self.subTest(alias=alias):
                self.assertEqual((await client.find_team(alias))["title"], expected)

    async def test_chinese_alias_uses_canonical_name_for_site_search(self):
        client = HltvClient(cache_ttl=0)
        client.get_top_teams = AsyncMock(return_value=[])
        client._search = AsyncMock(
            return_value={"teams": [{"id": "11283", "name": "Falcons"}]}
        )
        client.get_team_details = AsyncMock(
            side_effect=lambda team_id, title: {"id": team_id, "title": title}
        )

        team = await client.find_team("猎鹰")

        client._search.assert_awaited_once_with("Falcons")
        self.assertEqual(team["title"], "Falcons")

    def test_team_major_trophies_are_parsed_and_formatted(self):
        page = BeautifulSoup(
            """
            <h1 class="profile-team-name">Natus Vincere</h1>
            <div class="trophyHolder">
              <span class="trophyDescription majorTrophy" title="PGL Major Stockholm 2021"></span>
            </div>
            <div class="trophyHolder">
              <span class="trophyDescription" title="IEM Cologne 2021"></span>
            </div>
            """,
            "lxml",
        )

        team = HltvClient._parse_team_page(page, "Natus Vincere")

        self.assertEqual(team["major_trophies"], ["PGL Major Stockholm 2021"])
        self.assertEqual(len(team["trophies"]), 2)
        self.assertIn("Major 冠军：PGL Major Stockholm 2021", format_team(team))

    def test_team_history_uses_real_opponent_score_and_result(self):
        html = """
        <h1 class="profile-team-name">100 Thieves</h1>
        <div id="matchesBox"><table>
          <tr class="team-row">
            <td><span data-unix="1785081600000"></span></td>
            <td><div class="team-flex lost"></div></td>
            <td><a class="team-name">100 Thieves</a><a class="team-name">Spirit</a></td>
            <td><span class="score">1</span><span class="score">2</span></td>
            <td><a href="/matches/2368549/thieves-spirit">详情</a>
                <a class="event-name" href="/events/123/test-event">Test Event</a></td>
          </tr>
          <tr class="team-row">
            <td><span data-unix="1784995200000"></span></td>
            <td><div class="team-flex"></div></td>
            <td><a class="team-name">100 Thieves</a><a class="team-name">MOUZ</a></td>
            <td><span class="score">2</span><span class="score">0</span></td>
          </tr>
          <tr class="team-row">
            <td><span data-unix="1785168000000"></span></td>
            <td><div class="team-flex"></div></td>
            <td><a class="team-name">100 Thieves</a><a class="team-name">Lynn Vision</a></td>
            <td><span class="score">-</span><span class="score">-</span></td>
          </tr>
        </table></div>
        """

        team = HltvClient._parse_team_page(BeautifulSoup(html, "lxml"), "100 Thieves")

        self.assertEqual(
            [(item["opp"], item["score"], item["won"]) for item in team["recent"]],
            [
                ("Spirit", "1-2", False),
                ("MOUZ", "2-0", True),
                ("Lynn Vision", "", True),
            ],
        )
        self.assertEqual(team["recent"][0]["id"], "2368549")
        self.assertEqual(
            team["recent"][0]["url"],
            "https://www.hltv.org/matches/2368549/thieves-spirit",
        )
        self.assertEqual(team["recent"][0]["team1"], "100 Thieves")
        self.assertEqual(team["recent"][0]["team2"], "Spirit")
        self.assertEqual(team["recent"][0]["score1"], "1")
        self.assertEqual(team["recent"][0]["score2"], "2")
        self.assertEqual(team["recent"][0]["event"], "Test Event")
        self.assertFalse(team["recent"][0]["upcoming"])
        self.assertTrue(team["recent"][2]["upcoming"])
        self.assertEqual(team["recent"][2]["score1"], "")
        self.assertEqual(team["recent"][2]["score2"], "")

    def test_team_history_reads_grouped_event_id(self):
        page = BeautifulSoup(
            """
            <h1 class="profile-team-name">FaZe</h1>
            <div id="matchesBox"><table>
              <thead><tr class="event-header-cell">
                <th><a href="/events/9312/digital-crusade-draculan-season-7">
                  Digital Crusade DraculaN Season 7</a></th>
              </tr></thead>
              <tbody><tr class="team-row">
                <td><span data-unix="1792613400000"></span></td>
                <td><div class="team-flex"></div>
                    <a class="team-name">FaZe</a><a class="team-name">HEROIC</a></td>
                <td><span class="score">2</span><span class="score">1</span></td>
                <td><a href="/matches/2399633/heroic-vs-faze-test">Match</a></td>
              </tr></tbody>
            </table></div>
            """,
            "lxml",
        )

        team = HltvClient._parse_team_page(page, "FaZe")

        self.assertEqual(
            team["recent"][0]["event"], "Digital Crusade DraculaN Season 7"
        )
        self.assertEqual(team["recent"][0]["event_id"], "9312")


class RendererTests(unittest.TestCase):
    def test_live_detail_card_shows_three_maps_and_ten_players(self):
        def players(prefix):
            return [
                {
                    "nickname": f"{prefix}_player_{index}",
                    "kd": f"{20 - index}-{12 + index}",
                    "diff": f"{8 - index * 2:+d}",
                    "assists": str(index + 1),
                    "adr": f"{95 - index * 6:.1f}",
                    "kast": f"{80 - index * 2:.1f}%",
                }
                for index in range(5)
            ]

        snapshot = {
            "id": "2396559",
            "team1": "Spirit",
            "team2": "JiJieHao International",
            "event": "Esports World Cup 2026",
            "best_of": "BO3",
            "maps_score": "0:0",
            "current_map_name": "Mirage",
            "current_score": "9:10",
            "active_map_index": 1,
            "maps": [
                {"map": "Mirage", "s1": "9", "s2": "10", "played": True, "finished": False, "ordinal": 1},
                {"map": "Nuke", "s1": "-", "s2": "-", "played": False, "finished": False, "ordinal": 2},
                {"map": "Ancient", "s1": "-", "s2": "-", "played": False, "finished": False, "ordinal": 3},
            ],
            "live_stats": [
                {"team_id": "10", "players": players("spirit")},
                {"team_id": "20", "players": players("jijiehao")},
            ],
        }

        with tempfile.TemporaryDirectory() as temp:
            path = render_live_detail_card(
                snapshot,
                background_path=WIDE_BACKGROUND,
                output_dir=Path(temp),
            )
            with Image.open(path) as image:
                self.assertEqual(image.size, LIVE_DETAIL_CARD_SIZE)
                flat = Image.new("RGB", image.size, image.getpixel((0, 0)))
                self.assertIsNotNone(ImageChops.difference(image, flat).getbbox())

    def test_live_detail_table_keeps_background_visible(self):
        snapshot = {
            "id": "transparent-table",
            "team1": "A",
            "team2": "B",
            "current_map_name": "Nuke",
            "current_score": "3:1",
            "maps_score": "0:0",
            "best_of": "BO1",
            "active_map_index": 1,
            "maps": [
                {
                    "map": "Nuke",
                    "s1": "3",
                    "s2": "1",
                    "played": True,
                    "finished": False,
                    "ordinal": 1,
                }
            ],
            "live_stats": [
                {"players": [{"nickname": "alpha", "kd": "3-1"}]},
                {"players": [{"nickname": "bravo", "kd": "1-3"}]},
            ],
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            red = root / "red.png"
            blue = root / "blue.png"
            Image.new("RGB", LIVE_DETAIL_CARD_SIZE, (220, 40, 40)).save(red)
            Image.new("RGB", LIVE_DETAIL_CARD_SIZE, (40, 40, 220)).save(blue)
            red_card = render_live_detail_card(
                snapshot, background_path=red, output_dir=root / "red"
            )
            blue_card = render_live_detail_card(
                snapshot, background_path=blue, output_dir=root / "blue"
            )

            with Image.open(red_card) as red_image, Image.open(blue_card) as blue_image:
                self.assertNotEqual(
                    red_image.convert("RGB").getpixel((300, 400)),
                    blue_image.convert("RGB").getpixel((300, 400)),
                )

    def test_all_user_backgrounds_are_randomized(self):
        self.assertEqual(len(BACKGROUND_POOL), 7)
        self.assertTrue(all(path.is_file() for path in BACKGROUND_POOL))
        with patch("core.renderer.random.choice", return_value=CARD_BASE_BACKGROUND) as choose:
            self.assertEqual(_pick_background(None), CARD_BASE_BACKGROUND)
            choose.assert_called_once_with(BACKGROUND_POOL)
        self.assertEqual(_pick_background(WIDE_BACKGROUND), WIDE_BACKGROUND)

    def test_bundled_fonts_include_chinese_ui_glyphs(self):
        for path in (BUNDLED_FONT, BUNDLED_FONT_BOLD):
            font = ImageFont.truetype(str(path), 32)
            missing = bytes(font.getmask("\U0010ffff"))
            for character in "战队档案选手冠军数据中心全球赛事Sørensen":
                self.assertNotEqual(bytes(font.getmask(character)), missing, character)

    def test_team_and_player_cards_are_nonblank(self):
        team = {
            "title": "Layout Stress Team International",
            "valve_rank": "18",
            "world_rank": "23",
            "age": "24.1",
            "players": [{"name": f"Player {index}", "cc": "CN"} for index in range(1, 7)],
            "coach": "Very Long Coach Name",
            "weeks_top30": "42",
            "recent": [
                {"won": index % 2 == 0, "opp": f"Opponent {index}", "score": "2:1"}
                for index in range(5)
            ],
            "trophies": [f"Championship {index}" for index in range(1, 7)],
            "major_trophies": ["Championship 1", "Championship 4"],
        }
        player = {
            "nickname": "ZywOo",
            "name": "Mathieu Herbaut",
            "team": "Vitality",
            "nationality": "France",
            "age": "25",
            "rating": "1.33",
            "rating_label": "Rating 3.0",
            "major_wins": 3,
            "major_mvps": 3,
            "total_trophies": 27,
            "total_mvps": 32,
            "top20": [
                {"year": 2019, "rank": 1},
                {"year": 2020, "rank": 1},
                {"year": 2021, "rank": 2},
                {"year": 2022, "rank": 2},
                {"year": 2023, "rank": 1},
                {"year": 2024, "rank": 3},
                {"year": 2025, "rank": 1},
            ],
            "championships": [
                {"name": f"Championship Event {index}", "major": index == 4}
                for index in range(1, 11)
            ],
            "mvp_events": [f"MVP Event {index}" for index in range(1, 9)],
        }
        with tempfile.TemporaryDirectory() as temp:
            paths = [
                render_team_card(team, output_dir=Path(temp)),
                render_player_card(player, output_dir=Path(temp)),
            ]
            for index, path in enumerate(paths):
                with Image.open(path) as image:
                    expected = CARD_SIZE if index == 0 else PLAYER_CARD_SIZE
                    self.assertEqual(image.size, expected)
                    flat = Image.new("RGB", image.size, image.getpixel((0, 0)))
                    self.assertIsNotNone(ImageChops.difference(image, flat).getbbox())

    def test_rating_card_is_a_nonblank_hltv_style_table(self):
        players = [
            {
                "nickname": f"player{index}",
                "name": f"Player {index} 'player{index}' Example",
                "kd": f"{40 + index}-{35 + index}",
                "swing": f"{1.5 - index / 2:+.2f}%",
                "adr": f"{70 + index / 2:.1f}",
                "kast": f"{75 - index / 2:.1f}%",
                "rating": f"{1.25 - index / 10:.2f}",
            }
            for index in range(5)
        ]
        snapshot = {
            "team1": "FaZe",
            "team2": "Spirit",
            "event": "BLAST Bounty",
            "maps_score": "1:2",
            "rating_version": "3.0",
            "ratings": [
                {"team": "FaZe", "players": players},
                {"team": "Spirit", "players": list(reversed(players))},
            ],
        }

        with tempfile.TemporaryDirectory() as temp:
            path = render_rating_card(
                snapshot,
                background_path=WIDE_BACKGROUND,
                output_dir=Path(temp),
            )
            with Image.open(path) as image:
                self.assertEqual(image.size, RATING_CARD_SIZE)
                flat = Image.new("RGB", image.size, image.getpixel((0, 0)))
                self.assertIsNotNone(ImageChops.difference(image, flat).getbbox())

    def test_rating_table_keeps_random_background_visible(self):
        players = [
            {
                "nickname": f"player{index}",
                "kd": "10-8",
                "swing": "+2.00%",
                "adr": "82.5",
                "kast": "75.0%",
                "rating": "1.15",
            }
            for index in range(5)
        ]
        snapshot = {
            "id": "transparent-rating",
            "team1": "A",
            "team2": "B",
            "maps_score": "1:0",
            "ratings": [
                {"team": "A", "players": players},
                {"team": "B", "players": players},
            ],
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            red = root / "red.png"
            blue = root / "blue.png"
            Image.new("RGB", RATING_CARD_SIZE, (220, 40, 40)).save(red)
            Image.new("RGB", RATING_CARD_SIZE, (40, 40, 220)).save(blue)
            red_card = render_rating_card(
                snapshot, background_path=red, output_dir=root / "red"
            )
            blue_card = render_rating_card(
                snapshot, background_path=blue, output_dir=root / "blue"
            )

            with Image.open(red_card) as red_image, Image.open(blue_card) as blue_image:
                self.assertNotEqual(
                    red_image.convert("RGB").getpixel((300, 250)),
                    blue_image.convert("RGB").getpixel((300, 250)),
                )

    def test_list_cards_are_nonblank(self):
        matches = [
            {
                "date": "27-07-2026",
                "time": "18:00",
                "team1": f"Team Alpha {index}",
                "team2": f"Team Beta {index}",
                "event": "IEM Cologne Major 2026",
                "rating": 4,
                "current_map_name": "Ancient",
                "current_score": "7:5",
                "maps_score": "1:0",
            }
            for index in range(10)
        ]
        results = [
            {**match, "score1": "2", "score2": "1"} for match in matches
        ]
        ranking = [
            {"rank": index, "title": f"Ranked Team {index}", "points": 1000 - index, "region": "Europe"}
            for index in range(1, 11)
        ]
        events = [
            {"title": f"Event {index}", "start_date": "07-27", "end_date": "08-02"}
            for index in range(1, 11)
        ]
        news = [
            {
                "title": f"An English HLTV headline used to test bilingual layout {index}",
                "title_zh": f"这是一条用于测试双语标题排版的 HLTV 新闻 {index}",
            }
            for index in range(1, 11)
        ]
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            paths = [
                render_matches_card(matches, "今日赛程", output_dir=output),
                render_live_card(matches[:4], output_dir=output),
                render_results_card(results, "近期赛果", output_dir=output),
                render_ranking_card(ranking, "Valve VRS 排名", show_region=True, output_dir=output),
                render_events_card(events, output_dir=output),
                render_news_card(news, output_dir=output),
            ]
            for path in paths:
                with Image.open(path) as image:
                    expected = (
                        (1600, 862) if path.name.startswith("ranking_") else CARD_SIZE
                    )
                    self.assertEqual(image.size, expected)
                    flat = Image.new("RGB", image.size, image.getpixel((0, 0)))
                    self.assertIsNotNone(ImageChops.difference(image, flat).getbbox())

    def test_ranking_card_extends_for_thirty_teams(self):
        ranking = [
            {
                "rank": index,
                "title": f"Ranked Team {index}",
                "points": 1000 - index,
                "region": "Europe",
            }
            for index in range(1, 51)
        ]
        with tempfile.TemporaryDirectory() as temp:
            path = render_ranking_card(
                ranking,
                "Valve VRS 排名",
                show_region=True,
                max_items=30,
                output_dir=Path(temp),
            )
            with Image.open(path) as image:
                self.assertEqual(image.size, (1600, 1618))
                self.assertIsNotNone(
                    ImageChops.difference(
                        image, Image.new("RGB", image.size, image.getpixel((0, 0)))
                    ).getbbox()
                )


class TranslatorTests(unittest.TestCase):
    def test_default_timeout_allows_slow_edge_auth(self):
        self.assertEqual(Translator()._timeout, 30)

    def test_bing_config_parser_reads_page_tokens(self):
        page = (
            'IG:"abc123" data-iid="translator.5023.1" '
            'params_AbusePreventionHelper = [123,"token-value",3600000]'
        )

        self.assertEqual(
            Translator._parse_bing_config(page),
            ("abc123", "translator.5023.1", "123", "token-value"),
        )

    def test_edge_failure_uses_bing_fallback(self):
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        translator = Translator()

        async def run():
            with (
                patch("core.translator.aiohttp.ClientSession", return_value=Session()),
                patch.object(
                    translator,
                    "_get_token",
                    new=AsyncMock(return_value=None),
                ) as edge,
                patch.object(
                    translator,
                    "_translate_with_bing",
                    new=AsyncMock(return_value=["中文标题"]),
                ) as bing,
            ):
                result = await translator.translate(["English title"])
            edge.assert_awaited_once()
            bing.assert_awaited_once()
            return result

        self.assertEqual(asyncio.run(run()), ["中文标题"])


class PlayerTests(unittest.TestCase):
    HTML = """
    <div class="playerProfile">
      <h1 class="playerNickname">ZywOo</h1>
      <div class="playerRealname"><img title="France"> Mathieu Herbaut</div>
      <div class="playerInfoRow playerAge"><span class="listRight">25 years</span></div>
      <div class="playerInfoRow playerTeam"><a href="/team/9565/vitality">Vitality</a></div>
      <div class="playerInfoRow playerTop20"><span class="top20ListRight">
        <a href="/news/31000/top-20-players-of-2020-zywoo-1">#1</a><span class="top-20-year">('20)</span>
        <a href="/news/33000/top-20-players-of-2021-zywoo-2">#2</a><span class="top-20-year">('21)</span>
      </span></div>
      <div class="majorSection">
        <div class="majorWinner"><b>3</b> x Major winner</div>
        <div class="majorMVP"><b>3</b> x Major MVP</div>
      </div>
      <div class="trophySection"><div class="trophyRow">
        <div class="trophy"><div class="trophyHolder"><span class="trophyDescription" title="MVP winner at:&#10;Paris Major 2023&#10;IEM Cologne 2024"><img src="/img/static/event/mvpOld.png"><div class="mvp-count">2</div></span></div></div>
        <a class="trophy" href="/news/1/top"><div class="trophyHolder"><span class="trophyDescription" title="#1 best player in 19"><img src="/img/static/event/trophies/2019/1.png"></span></div></a>
        <a class="trophy" href="/events/1/major"><div class="trophyHolder"><span class="trophyDescription majorTrophy" title="Paris Major 2023"><img src="/img/static/event/trophies/major.png"></span></div></a>
        <a class="trophy" href="/events/2/iem"><div class="trophyHolder"><span class="trophyDescription" title="IEM Cologne 2024"><img src="https://img-cdn.hltv.org/eventtrophy/test.png"></span></div></a>
      </div></div>
      <div class="playerpage-container"><div class="player-stat">
        <b>Rating 3.0</b><span class="statsVal"><p>1.33</p></span>
      </div></div>
    </div>
    """

    def test_player_honors_are_parsed_and_formatted(self):
        page = BeautifulSoup(self.HTML, "lxml")
        player = HltvClient._parse_player_page(page, 11893, "ZywOo")

        self.assertEqual(
            [(item["year"], item["rank"]) for item in player["top20"]],
            [(2019, 1), (2020, 1), (2021, 2)],
        )
        self.assertEqual(player["major_wins"], 3)
        self.assertEqual(player["major_mvps"], 3)
        self.assertEqual(player["total_trophies"], 2)
        self.assertEqual(player["total_mvps"], 2)
        self.assertEqual(player["mvp_events"], ["Paris Major 2023", "IEM Cologne 2024"])

        text = format_player(player)
        self.assertIn("HLTV TOP20：2019 #1、2020 #1、2021 #2", text)
        self.assertIn("Major 3 冠（3 次 MVP）", text)
        self.assertIn("赛事冠军 2 次", text)
        self.assertIn("最近冠军：Paris Major 2023、IEM Cologne 2024", text)


if __name__ == "__main__":
    unittest.main()
