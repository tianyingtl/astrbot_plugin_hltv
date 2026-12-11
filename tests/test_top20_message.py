import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]


def _load_main_module():
    astrbot = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    api = sys.modules.setdefault("astrbot.api", types.ModuleType("astrbot.api"))
    event_module = types.ModuleType("astrbot.api.event")
    star_module = types.ModuleType("astrbot.api.star")

    class MessageChain:
        def __init__(self):
            self.chain = []

        def message(self, text):
            self.chain.append(("text", text))
            return self

        def at(self, name, user_id):
            self.chain.append(("at", (name, user_id)))
            return self

        def file_image(self, path):
            self.chain.append(("image", path))
            return self

    class Filter:
        EventMessageType = types.SimpleNamespace(ALL="all")

        @staticmethod
        def command_group(*_args, **_kwargs):
            def decorate(function):
                function.command = lambda *_a, **_kw: lambda child: child
                return function

            return decorate

        @staticmethod
        def event_message_type(*_args, **_kwargs):
            return lambda function: function

        @staticmethod
        def llm_tool(name=None, **_kwargs):
            def decorate(function):
                function.llm_tool_name = name or function.__name__
                return function

            return decorate

    class Star:
        def __init__(self, context):
            self.context = context

    api.AstrBotConfig = dict
    api.logger = types.SimpleNamespace(
        error=lambda *_args, **_kwargs: None,
        info=lambda *_args, **_kwargs: None,
        warning=lambda *_args, **_kwargs: None,
    )
    event_module.AstrMessageEvent = object
    event_module.MessageChain = MessageChain
    event_module.filter = Filter
    star_module.Context = object
    star_module.Star = Star
    astrbot.api = api
    sys.modules["astrbot.api.event"] = event_module
    sys.modules["astrbot.api.star"] = star_module

    package_name = "_hltv_plugin_test"
    package = types.ModuleType(package_name)
    package.__path__ = [str(ROOT)]
    sys.modules[package_name] = package
    spec = importlib.util.spec_from_file_location(
        f"{package_name}.main", ROOT / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Top20MessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_player_news_and_image_are_sent_in_one_message(self):
        module = _load_main_module()

        class Client:
            @staticmethod
            def latest_top20_year():
                return 2025

            @staticmethod
            async def get_top20_player(year, rank):
                return {
                    "year": year,
                    "rank": rank,
                    "name": "NiKo",
                    "title": "Top 20 players of 2025: NiKo (18)",
                    "description": "Season summary.",
                    "url": "https://www.hltv.org/news/43505/example",
                    "image_path": Path("official.jpg"),
                }

        class Event:
            @staticmethod
            def plain_result(text):
                return [("text", text)]

            @staticmethod
            def chain_result(chain):
                return chain

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False
        plugin.translate_news = False

        results = [
            result
            async for result in plugin.top20(Event(), year="2025", rank="18")
        ]

        self.assertEqual(len(results), 1)
        self.assertEqual([kind for kind, _value in results[0]], ["text", "image"])
        self.assertIn("Top 20 players of 2025", results[0][0][1])
        self.assertEqual(results[0][1], ("image", "official.jpg"))


class HltvKnowledgeToolTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _plugin(module, client):
        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = client
        plugin.max_items = 10
        plugin.default_days = 1
        return plugin

    def test_tool_is_registered_with_two_documented_arguments(self):
        module = _load_main_module()

        self.assertEqual(module.HltvPlugin.query_hltv.llm_tool_name, "query_hltv")
        doc = module.HltvPlugin.query_hltv.__doc__ or ""
        self.assertIn("category(string)", doc)
        self.assertIn("query(string)", doc)
        self.assertIn("必须优先调用本工具", doc)
        self.assertIn("赛事名称/简称", doc)

    async def test_live_query_uses_fresh_snapshot_and_plain_text(self):
        module = _load_main_module()

        class Client:
            async def get_live_matches(self):
                return [
                    {
                        "id": 1,
                        "url": "https://www.hltv.org/matches/1/test",
                        "team1": "Natus Vincere",
                        "team2": "Vitality",
                        "event": "IEM Test",
                        "best_of": "BO3",
                    }
                ]

            async def get_live_snapshot(self, _match):
                return {
                    "maps_score": "1:0",
                    "current_map_name": "Nuke",
                    "current_score": "8:4",
                }

        text = await self._plugin(module, Client()).query_hltv(
            object(), category="live", query="NAVI"
        )

        self.assertIn("小局  Nuke   Natus Vincere 8:4 Vitality", text)
        self.assertIn("大局  BO3  Natus Vincere 1:0 Vitality", text)

    async def test_text_tool_routes_all_reference_categories(self):
        module = _load_main_module()

        class Client:
            @staticmethod
            def latest_top20_year():
                return 2025

            async def get_matches(self, days=1):
                self.schedule_days = days
                return [
                    {
                        "date": "15-08-2026",
                        "time": "18:00",
                        "team1": "Natus Vincere",
                        "team2": "Vitality",
                        "event": "IEM Test",
                    },
                    {
                        "date": "15-08-2026",
                        "time": "20:00",
                        "team1": "Spirit",
                        "team2": "Liquid",
                        "event": "Other Event",
                    },
                ]

            async def get_results(self, days=1):
                self.result_days = days
                return [
                    {
                        "date": "14-08-2026",
                        "team1": "Natus Vincere",
                        "team2": "Vitality",
                        "score1": 2,
                        "score2": 1,
                        "event": "IEM Test",
                    }
                ]

            async def get_top_teams(self, _limit):
                return [{"rank": 1, "title": "Vitality", "points": 1000}]

            async def get_events(self):
                return [
                    {"title": "IEM Test", "start_date": "15-08", "end_date": "20-08"},
                    {"title": "BLAST Test", "start_date": "21-08", "end_date": "23-08"},
                ]

            async def find_team(self, name):
                return {"title": name, "world_rank": 1, "players": []}

            async def find_player(self, nickname):
                return {"nickname": nickname, "name": "Test Player", "team": "Test Team"}

            async def get_news(self):
                return [{"title": "NAVI win IEM Test", "url": "https://www.hltv.org/news/1/test"}]

            async def get_news_detail(self, _url):
                return {"title": "NAVI win IEM Test", "paragraphs": ["Match report."]}

            async def get_top20_players(self, year):
                return [{"rank": rank, "name": f"Player {rank}"} for rank in range(1, 21)]

            async def get_top20_player(self, year, rank):
                return {
                    "title": f"Top 20 players of {year}: NiKo ({rank})",
                    "description": "Season summary.",
                    "url": "https://www.hltv.org/news/1/top20",
                }

        client = Client()
        plugin = self._plugin(module, client)

        event = object()
        schedule = await plugin.query_hltv(event, "schedule", "NAVI 7天")
        results = await plugin.query_hltv(event, "results", "NAVI 3天")
        ranking = await plugin.query_hltv(event, "ranking", "hltv")
        events = await plugin.query_hltv(event, "events", "IEM")
        team = await plugin.query_hltv(event, "team", "NAVI")
        player = await plugin.query_hltv(event, "player", "NiKo")
        news = await plugin.query_hltv(event, "news", "1")
        top20 = await plugin.query_hltv(event, "top20", "2025")
        top20_player = await plugin.query_hltv(event, "top20", "2025 18")

        self.assertEqual(client.schedule_days, 7)
        self.assertIn("Natus Vincere", schedule)
        self.assertNotIn("Spirit", schedule)
        self.assertEqual(client.result_days, 3)
        self.assertIn("Natus Vincere 2 : 1 Vitality", results)
        self.assertIn("#1 Vitality", ranking)
        self.assertIn("IEM Test", events)
        self.assertNotIn("BLAST Test", events)
        self.assertIn("HLTV #1", team)
        self.assertIn("NiKo", player)
        self.assertIn("Match report.", news)
        self.assertIn("#01  Player 1", top20)
        self.assertIn("NiKo (18)", top20_player)

    async def test_match_queries_accept_event_aliases(self):
        module = _load_main_module()

        class Client:
            async def get_matches(self, days=1):
                return [
                    {
                        "date": "15-08-2026",
                        "time": "18:00",
                        "team1": "TYLOO",
                        "team2": "Lynn Vision",
                        "event": "Esports World Cup 2026",
                    },
                    {
                        "date": "15-08-2026",
                        "time": "20:00",
                        "team1": "Natus Vincere",
                        "team2": "Vitality",
                        "event": "IEM Cologne 2026",
                    },
                ]

            async def get_results(self, days=1):
                return [
                    {
                        "date": "14-08-2026",
                        "team1": "Spirit",
                        "team2": "Liquid",
                        "score1": 2,
                        "score2": 1,
                        "event": "Esports World Cup 2026",
                    },
                    {
                        "date": "14-08-2026",
                        "team1": "MOUZ",
                        "team2": "Falcons",
                        "score1": 0,
                        "score2": 2,
                        "event": "BLAST Open 2026",
                    },
                ]

            async def get_live_matches(self):
                return [
                    {
                        "id": 1,
                        "team1": "Ninjas in Pyjamas",
                        "team2": "BetBoom",
                        "event": "Esports World Cup 2026",
                        "best_of": "BO3",
                    },
                    {
                        "id": 2,
                        "team1": "G2",
                        "team2": "FaZe",
                        "event": "IEM Cologne 2026",
                        "best_of": "BO3",
                    },
                ]

            async def get_live_snapshot(self, match):
                return {
                    "maps_score": "0:0",
                    "current_map_name": "Mirage",
                    "current_score": "5:3",
                }

        plugin = self._plugin(module, Client())
        event = object()

        schedule = await plugin.query_hltv(event, "schedule", "EWC")
        schedule_cn = await plugin.query_hltv(event, "schedule", "电竞世界杯")
        results = await plugin.query_hltv(event, "results", "EWC")
        live = await plugin.query_hltv(event, "live", "EWC")

        for text in (schedule, schedule_cn, results, live):
            self.assertIn("Esports World Cup 2026", text)
        self.assertNotIn("IEM Cologne 2026", schedule)
        self.assertNotIn("BLAST Open 2026", results)
        self.assertNotIn("G2", live)

    async def test_missing_category_falls_back_to_player_lookup(self):
        module = _load_main_module()

        class Client:
            async def find_player(self, nickname):
                return {
                    "nickname": nickname,
                    "name": "Nikola Kovač",
                    "team": "Falcons",
                    "top20": [{"year": 2025, "rank": 18}],
                }

        text = await self._plugin(module, Client()).query_hltv(
            object(), query="NiKo"
        )

        self.assertIn("NiKo", text)
        self.assertIn("2025 #18", text)


class LiveCommandTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _watch_plugin(module):
        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin._opening_tasks = {}
        plugin._live_notice_lock = asyncio.Lock()
        plugin.live_poll_interval = 45
        return plugin

    async def test_waiting_subscribers_share_feed_and_get_at_before_next_poll(self):
        module = _load_main_module()
        plugin = self._watch_plugin(module)
        plugin.context = types.SimpleNamespace(send_message=AsyncMock(return_value=True))
        match = {"id": "123", "url": "https://www.hltv.org/matches/123/test",
                 "team1": "FaZe", "team2": "NAVI"}
        waiting = {**match, "status": "live", "current_map_name": "Mirage",
                   "active_map_index": 1, "current_score": "0:0", "round_live": False,
                   "best_of": "BO3", "_opening_config": {"list_id": "123"}}
        opening = {**waiting, "round_live": True}
        first_point = {**opening, "current_score": "0:1", "round_live": False}
        release = asyncio.Event()

        async def feed(_snapshot, after_map):
            self.assertEqual(after_map, 0)
            await release.wait()
            return opening

        plugin.client = types.SimpleNamespace(
            get_match_snapshot=AsyncMock(side_effect=[waiting, waiting, first_point]),
            wait_for_map_opening=AsyncMock(side_effect=feed),
        )
        with tempfile.TemporaryDirectory() as temp:
            plugin.live_subscriptions = module.LiveSubscriptionStore(Path(temp) / "subscriptions.json")
            for user_id in ("42", "43"):
                plugin.live_subscriptions.add(
                    match, None, umo="group:1", user_id=user_id, user_name=user_id,
                    pending_start=True,
                )
            await plugin._poll_live_subscriptions()
            task = plugin._opening_tasks["123"]
            await plugin._poll_live_subscriptions()
            self.assertIs(plugin._opening_tasks["123"], task)
            plugin.context.send_message.assert_not_awaited()

            release.set()
            await asyncio.wait_for(task, timeout=1)
            plugin.client.wait_for_map_opening.assert_awaited_once()
            sent = [args.args[1].chain for args in plugin.context.send_message.await_args_list]
            self.assertEqual([chain[0][1][1] for chain in sent], ["42", "43"])
            self.assertTrue(all("0:0" in chain[1][1] for chain in sent))
            self.assertEqual(plugin.client.get_match_snapshot.await_count, 2)

            await plugin._poll_live_subscriptions()
            self.assertEqual(plugin.context.send_message.await_count, 2)

    async def test_map_opening_feed_is_armed_while_previous_map_is_still_playing(self):
        module = _load_main_module()
        plugin = self._watch_plugin(module)
        plugin.context = types.SimpleNamespace(send_message=AsyncMock(return_value=True))
        match = {"id": "123", "url": "https://www.hltv.org/matches/123/test",
                 "team1": "FURIA", "team2": "Spirit", "live": True}
        second_map = {
            **match, "status": "live", "best_of": "BO3", "map_total": 3,
            "active_map_index": 2, "current_map_name": "Dust2", "current_score": "5:3",
            "round_live": True, "_opening_config": {"list_id": "123"},
            "maps": [{"map": "Ancient", "finished": True}, {"map": "Dust2"}, {"map": "Mirage"}],
        }
        third_map = {**second_map, "active_map_index": 3, "current_map_name": "Mirage"}
        keep_open = asyncio.Event()

        async def feed(_snapshot, _after_map):
            await keep_open.wait()

        plugin.client = types.SimpleNamespace(
            get_match_snapshot=AsyncMock(side_effect=[second_map, second_map, third_map, third_map]),
            wait_for_map_opening=AsyncMock(side_effect=feed),
        )
        with tempfile.TemporaryDirectory() as temp:
            plugin.live_subscriptions = module.LiveSubscriptionStore(Path(temp) / "subscriptions.json")
            plugin.live_subscriptions.add(
                match, second_map, umo="group:1", user_id="42", user_name="viewer",
            )
            await plugin._poll_live_subscriptions()
            task = plugin._opening_tasks["123"]
            try:
                await asyncio.sleep(0)
                await plugin._poll_live_subscriptions()
                self.assertIs(plugin._opening_tasks["123"], task)
                plugin.client.wait_for_map_opening.assert_awaited_once_with(second_map, 2)
                plugin.context.send_message.assert_not_awaited()

                await plugin._poll_live_subscriptions()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), timeout=1)
                await plugin._poll_live_subscriptions()
                self.assertEqual(plugin._opening_tasks, {})
                plugin.client.wait_for_map_opening.assert_awaited_once()
                plugin.context.send_message.assert_awaited_once()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_spoiler_delay_names_dispatch_to_the_same_command(self):
        module = _load_main_module()
        calls = []

        class Event:
            @staticmethod
            def plain_result(text):
                return text

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)

        async def fake_antijutou(_event, minutes=""):
            calls.append(minutes)
            yield "ok"

        plugin.antijutou = fake_antijutou
        for name in ("防剧透", "antijutou"):
            results = [
                result
                async for result in plugin._dispatch(
                    Event(), ["/hltv", name, "12.75"]
                )
            ]
            self.assertEqual(results, ["ok"])

        self.assertEqual(calls, ["12.75", "12.75"])

    def test_spoiler_delay_parser_accepts_any_number_without_units(self):
        module = _load_main_module()

        self.assertEqual(module.HltvPlugin._parse_spoiler_minutes("0.5"), 0.5)
        self.assertEqual(module.HltvPlugin._parse_spoiler_minutes("20"), 20)
        self.assertEqual(module.HltvPlugin._parse_spoiler_minutes("-2"), -2)
        self.assertEqual(module.HltvPlugin._parse_spoiler_minutes("12.75"), 12.75)
        self.assertIsNone(module.HltvPlugin._parse_spoiler_minutes("20 min"))
        self.assertIsNone(module.HltvPlugin._parse_spoiler_minutes("-2分钟"))
        self.assertIsNone(module.HltvPlugin._parse_spoiler_minutes("NaN"))
        self.assertIsNone(module.HltvPlugin._parse_spoiler_minutes("Infinity"))

    async def test_spoiler_delay_command_adjusts_current_event_and_reports_total(self):
        module = _load_main_module()

        class Client:
            @staticmethod
            async def get_live_matches(min_stars=0):
                self.assertEqual(min_stars, 1)
                return [
                    {"event": "Esports World Cup 2026", "rating": 5},
                    {"event": "Esports World Cup 2026", "rating": 4},
                    {"event": "Small Event", "rating": 2},
                ]

        class Event:
            message_str = "/hltv 防剧透 20"

            @staticmethod
            def plain_result(text):
                return text

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        with tempfile.TemporaryDirectory() as temp:
            plugin.spoiler_delays = module.SpoilerDelayStore(
                Path(temp) / "spoiler-delays.json"
            )
            results = [result async for result in plugin.antijutou(Event(), "20")]
            self.assertIn("当前 Rating 推送延迟：20 分钟", results[0])
            self.assertNotIn("额外延迟", results[0])
            self.assertEqual(
                plugin._rating_delay_seconds("Esports World Cup 2026"), 1200
            )
            self.assertEqual(plugin._rating_delay_seconds("Other Event 2026"), 0)

            Event.message_str = "/hltv antijutou -2"
            results = [result async for result in plugin.antijutou(Event(), "-2")]
            self.assertIn("当前 Rating 推送延迟：18 分钟", results[0])

            Event.message_str = "/hltv 防剧透 -100"
            results = [result async for result in plugin.antijutou(Event(), "-100")]
            self.assertIn("当前 Rating 推送延迟：0 分钟", results[0])

    async def test_spoiler_delay_command_rejects_missing_or_ambiguous_live_events(self):
        module = _load_main_module()

        class Client:
            matches = []

            @classmethod
            async def get_live_matches(cls, min_stars=0):
                return cls.matches

        class Event:
            message_str = "/hltv 防剧透 20"

            @staticmethod
            def plain_result(text):
                return text

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        results = [result async for result in plugin.antijutou(Event(), "20")]
        self.assertIn("没有正在进行的大赛", results[0])

        Client.matches = [
            {"event": "Event A", "rating": 5},
            {"event": "Event B", "rating": 5},
            {"event": "Event C", "rating": 2},
        ]
        results = [result async for result in plugin.antijutou(Event(), "20")]
        self.assertIn("多个并列最高星级", results[0])
        self.assertIn("Event A", results[0])
        self.assertIn("Event B", results[0])
        self.assertNotIn("Event C", results[0])

    async def test_live_command_outputs_snapshot_small_and_series_scores(self):
        module = _load_main_module()

        class Client:
            async def get_live_matches(self, min_stars=0):
                return [
                    {
                        "id": 1,
                        "url": "https://www.hltv.org/matches/1/test",
                        "team1": "Team A",
                        "team2": "Team B",
                        "event": "Test Event",
                        "rating": 5,
                        "best_of": "BO3",
                    }
                ]

            async def get_live_snapshot(self, match):
                return {
                    "maps_score": "1:1",
                    "current_map": "Nuke 18:17",
                    "current_map_name": "Nuke",
                    "current_score": "18:17",
                }

            async def get_delayed_matches(self, min_stars=0):
                return []

            async def get_matches(self, days=1, min_stars=0):
                return []

        class Event:
            message_str = "/hltv live"

            @staticmethod
            def plain_result(text):
                return text

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False
        plugin.min_stars = 0
        plugin.event_keywords = []

        with patch.object(
            module, "render_live_card", side_effect=RuntimeError("force text fallback")
        ):
            results = [result async for result in plugin.live(Event())]

        self.assertEqual(len(results), 1)
        self.assertIn("小局  Nuke   Team A 18:17 Team B", results[0])
        self.assertIn("大局  BO3  Team A 1:1 Team B", results[0])
        self.assertLess(results[0].index("小局"), results[0].index("大局"))

    async def test_live_numbers_subscribe_matches_from_the_shown_list(self):
        module = _load_main_module()

        class Client:
            async def get_live_matches(self, min_stars=0):
                return [
                    {
                        "id": index,
                        "url": f"https://www.hltv.org/matches/{index}/test",
                        "team1": f"Team {index}A",
                        "team2": f"Team {index}B",
                        "event": "Test Event",
                        "rating": 3,
                        "live": True,
                    }
                    for index in range(1, 5)
                ]

            async def get_live_snapshot(self, match):
                return {
                    "status": "live",
                    "active_map_index": 1,
                    "current_map_name": "Nuke",
                    "current_score": "3:2",
                    "maps_score": "0:0",
                    "map_ratings": [],
                }

            async def get_delayed_matches(self, min_stars=0):
                return []

            async def get_matches(self, days=1, min_stars=0):
                return []

        class Event:
            unified_msg_origin = "group:1"

            def __init__(self, message):
                self.message_str = message

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def get_sender_name():
                return "Chiaki"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False
        plugin.min_stars = 0
        plugin.event_keywords = []
        plugin._live_selection_cache = {}
        plugin._ensure_live_watch_task = lambda: None

        with tempfile.TemporaryDirectory() as temp:
            plugin.live_subscriptions = module.LiveSubscriptionStore(
                Path(temp) / "subscriptions.json"
            )
            with patch.object(module, "render_live_card", return_value=Path("live.png")):
                listing = [result async for result in plugin.live(Event("/hltv live"))]
                subscribed = [
                    result
                    async for result in plugin.live(Event("/hltv live 1 3"))
                ]
            with patch.object(
                module,
                "render_live_detail_card",
                side_effect=RuntimeError("force text fallback"),
            ):
                team_subscribed = [
                    result
                    async for result in plugin.live(Event("/hltv live Team 2A"))
                ]

            self.assertEqual(listing[0], ("image", "live.png"))
            self.assertEqual(len(listing), 2)
            self.assertIn("/hltv live 1 2 3", listing[1])
            self.assertIn("/hltv live 战队名", listing[1])
            self.assertIn("想订阅比赛", listing[1])
            self.assertIn("想看某场实时战绩或订阅指定战队", listing[1])
            self.assertIn("已订阅 2 场", subscribed[0])
            self.assertIn("Team 1A vs Team 1B", subscribed[0])
            self.assertIn("Team 3A vs Team 3B", subscribed[0])
            self.assertIn("已订阅 1 场", team_subscribed[0])
            self.assertEqual(
                [item["match_id"] for item in plugin.live_subscriptions.all()],
                ["1", "3", "2"],
            )

    async def test_mid_match_subscription_sends_completed_map_rating(self):
        module = _load_main_module()
        match = {
            "id": "77",
            "url": "https://www.hltv.org/matches/77/spirit-liquid",
            "team1": "Spirit",
            "team2": "Liquid",
            "event": "Test Event",
            "rating": 3,
            "live": True,
        }
        snapshot = {
            "status": "live",
            "best_of": "BO3",
            "active_map_index": 2,
            "current_map_name": "Ancient",
            "current_score": "5:4",
            "maps_score": "1:0",
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "score": "13:7",
                    "ratings": [
                        {"team": "Spirit", "players": [{"nickname": "donk", "rating": "1.50"}]}
                    ],
                }
            ],
        }

        class Client:
            async def get_live_matches(self, min_stars=0):
                return [dict(match)]

            async def get_live_snapshot(self, item):
                return dict(snapshot)

        class Event:
            unified_msg_origin = "group:1"

            def __init__(self, message):
                self.message_str = message

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def get_sender_name():
                return "Chiaki"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False
        plugin.min_stars = 0
        plugin.event_keywords = []
        plugin._live_selection_cache = {}
        plugin._ensure_live_watch_task = lambda: None

        with tempfile.TemporaryDirectory() as temp:
            plugin.live_subscriptions = module.LiveSubscriptionStore(
                Path(temp) / "subscriptions.json"
            )
            with patch.object(
                module, "render_live_card", return_value=Path("live.png")
            ):
                [result async for result in plugin.live(Event("/hltv live"))]

            with patch.object(
                module, "render_rating_card", return_value=Path("map-1.png")
            ) as render:
                subscribed = [
                    result async for result in plugin.live(Event("/hltv live 1"))
                ]
                subscribed_again = [
                    result async for result in plugin.live(Event("/hltv live 1"))
                ]

        self.assertEqual(len(subscribed), 2)
        self.assertIn("已打完的地图 Rating 随后发出", subscribed[0])
        self.assertEqual(subscribed[1], ("image", "map-1.png"))
        self.assertEqual(render.call_count, 1)
        self.assertEqual(render.call_args.kwargs["map_rating"]["index"], 1)
        self.assertEqual(len(subscribed_again), 1)
        self.assertNotIn("已打完的地图 Rating", subscribed_again[0])
        item = plugin.live_subscriptions.all()[0]
        self.assertEqual(item["sent_map_ratings"], [1])

    async def test_live_team_uses_detail_snapshot_and_single_detail_card(self):
        module = _load_main_module()
        match = {
            "id": "123",
            "url": "https://www.hltv.org/matches/123/test",
            "team1": "Spirit",
            "team2": "JiJieHao",
            "event": "EWC",
            "live": True,
        }
        snapshot = {
            **match,
            "status": "live",
            "best_of": "BO3",
            "current_map_name": "Mirage",
            "current_score": "9:10",
            "maps_score": "0:0",
            "active_map_index": 1,
            "maps": [
                {"map": "Mirage", "played": True, "finished": False, "ordinal": 1},
                {"map": "Nuke", "played": False, "finished": False, "ordinal": 2},
                {"map": "Ancient", "played": False, "finished": False, "ordinal": 3},
            ],
            "live_stats": [
                {"team_id": "10", "players": [{"nickname": "donk", "kd": "20-13"}]},
                {"team_id": "20", "players": [{"nickname": "sinnopsyy", "kd": "15-13"}]},
            ],
            "map_ratings": [],
        }

        class Client:
            get_match_snapshot = AsyncMock(return_value=snapshot)

            async def get_live_matches(self, min_stars=0):
                return [dict(match)]

            async def get_live_snapshot(self, _match):
                raise AssertionError("detail snapshot should be used")

        class Event:
            message_str = "/hltv live Spirit"
            unified_msg_origin = "group:1"

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def get_sender_name():
                return "Chiaki"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False
        plugin._ensure_live_watch_task = lambda: None

        with tempfile.TemporaryDirectory() as temp:
            plugin.live_subscriptions = module.LiveSubscriptionStore(
                Path(temp) / "subscriptions.json"
            )
            with patch.object(
                module, "render_live_detail_card", return_value=Path("detail.png")
            ) as render:
                results = [result async for result in plugin.live(Event())]

        self.assertEqual(results, [("image", "detail.png")])
        plugin.client.get_match_snapshot.assert_awaited_once_with(
            "123", match["url"], watch=True
        )
        rendered = render.call_args.args[0]
        self.assertEqual(len(rendered["maps"]), 3)
        self.assertEqual(len(rendered["live_stats"]), 2)
        self.assertEqual(len(plugin.live_subscriptions.all()), 1)

    async def test_rating_command_lists_matches_and_selects_map_by_two_indexes(self):
        module = _load_main_module()
        live_match = {
            "id": "123",
            "url": "https://www.hltv.org/matches/123/spirit-flyquest",
            "team1": "Spirit",
            "team2": "FlyQuest",
            "event": "Live Event",
            "live": True,
        }
        finished_match = {
            "id": "122",
            "url": "https://www.hltv.org/matches/122/spirit-mongolz",
            "team1": "Spirit",
            "team2": "The MongolZ",
            "event": "Finished Event",
            "date": "08-10-2026",
            "score1": 2,
            "score2": 1,
        }
        snapshot = {
            "status": "live",
            "team1": "Spirit",
            "team2": "FlyQuest",
            "event": "Live Event",
            "best_of": "BO3",
            "maps": [
                {"map": "Nuke", "ordinal": 1},
                {"map": "Ancient", "ordinal": 2},
                {"map": "Mirage", "ordinal": 3},
            ],
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "score": "13:7",
                    "ratings": [
                        {"team": "Spirit", "players": [{"nickname": "donk", "rating": "1.50"}]}
                    ],
                },
                {
                    "index": 2,
                    "map": "Ancient",
                    "score": "8:13",
                    "ratings": [
                        {"team": "Spirit", "players": [{"nickname": "donk", "rating": "1.10"}]}
                    ],
                },
            ],
        }

        class Client:
            get_match_snapshot = AsyncMock(return_value=snapshot)

            async def get_live_matches(self):
                return [live_match]

            async def get_results(self, days=1):
                if days != 7:
                    raise AssertionError(f"expected 7 days, got {days}")
                return [finished_match]

        class Store:
            def all(self):
                return [
                    {
                        "match_id": "123",
                        "url": live_match["url"],
                        "team1": "Spirit",
                        "team2": "FlyQuest",
                        "event": "Live Event",
                    }
                ]

        class Event:
            unified_msg_origin = "group:1"

            def __init__(self, message):
                self.message_str = message

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.live_subscriptions = Store()
        plugin.max_items = 5
        plugin._rating_selection_cache = {}

        results = [result async for result in plugin.rating(Event("/hltv rating Spirit"))]
        self.assertIn("1. [追踪中] Spirit vs FlyQuest", results[0])
        self.assertIn("2. [已结束] Spirit 2:1 The MongolZ", results[0])
        self.assertIn("/hltv rating Spirit 比赛序号 地图序号", results[0])

        with patch.object(
            module, "render_rating_card", return_value=Path("map-1.png")
        ) as render:
            results = [
                result
                async for result in plugin.rating(Event("/hltv rating Spirit 1 1"))
            ]

        self.assertEqual(results, [("image", "map-1.png")])
        self.assertEqual(render.call_args.kwargs["map_rating"]["index"], 1)
        plugin.client.get_match_snapshot.assert_awaited_with("123", live_match["url"])

    async def test_rating_prefers_team_page_when_results_are_truncated(self):
        module = _load_main_module()
        finished = {
            "id": "9002",
            "url": "https://www.hltv.org/matches/9002/falcons-lynn-vision",
            "team1": "Falcons",
            "team2": "Lynn Vision",
            "score1": "2",
            "score2": "1",
            "event": "IEM Test",
            "date": "10-08",
            "upcoming": False,
        }
        upcoming = {
            "id": "9003",
            "url": "https://www.hltv.org/matches/9003/falcons-mongolz",
            "team1": "Falcons",
            "team2": "The MongolZ",
            "score1": "",
            "score2": "",
            "date": "10-10",
            "upcoming": True,
        }

        class Client:
            find_team = AsyncMock(return_value={"recent": [finished, upcoming]})
            get_match_snapshot = AsyncMock(side_effect=AssertionError)

            async def get_live_matches(self):
                return []

            async def get_results(self, days=1):
                return []

        class Event:
            unified_msg_origin = "group:1"

            def __init__(self, message):
                self.message_str = message

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def plain_result(text):
                return text

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.live_subscriptions = types.SimpleNamespace(all=lambda: [])
        plugin.max_items = 5
        plugin._rating_selection_cache = {}

        results = [result async for result in plugin.rating(Event("/hltv rating 猎鹰"))]
        self.assertIn("1. [近期比赛] Falcons 2:1 Lynn Vision", results[0])
        self.assertIn("2. [待开赛] Falcons vs The MongolZ", results[0])
        self.assertIn("HLTV 战队页", results[0])
        plugin.client.find_team.assert_awaited_once_with("猎鹰")

        results = [
            result async for result in plugin.rating(Event("/hltv rating 猎鹰 2"))
        ]
        self.assertIn("这场比赛还没开赛，暂无 Rating", results[0])
        plugin.client.get_match_snapshot.assert_not_awaited()

    async def test_rating_shorthand_and_bo1_return_one_card(self):
        module = _load_main_module()
        snapshot = {
            "status": "finished",
            "team1": "Team A",
            "team2": "Team B",
            "event": "BO1 Event",
            "best_of": "BO1",
            "maps": [{"map": "Nuke", "ordinal": 1}],
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "score": "13:9",
                    "ratings": [{"team": "Team A", "players": [{"nickname": "a"}]}],
                }
            ],
            "ratings": [{"team": "Team A", "players": [{"nickname": "a"}]}],
        }

        class Client:
            get_match_snapshot = AsyncMock(return_value=snapshot)

            async def get_live_matches(self):
                return []

            async def get_results(self, days=1):
                return [
                    {
                        "id": "900",
                        "url": "https://www.hltv.org/matches/900/a-b",
                        "team1": "Team A",
                        "team2": "Team B",
                        "event": "BO1 Event",
                        "date": "08-10-2026",
                        "score1": 1,
                        "score2": 0,
                    }
                ]

        class Event:
            unified_msg_origin = "group:1"

            def __init__(self, message):
                self.message_str = message

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.live_subscriptions = types.SimpleNamespace(all=lambda: [])
        plugin.max_items = 5
        plugin._rating_selection_cache = {}

        with patch.object(module, "render_rating_card", return_value=Path("bo1.png")):
            [result async for result in plugin.rating(Event("/hltv rating Team A"))]
            results = [result async for result in plugin.rating(Event("/hltv rating 1"))]

        self.assertEqual(results, [("image", "bo1.png")])
        plugin.client.get_match_snapshot.assert_awaited_with(
            "900", "https://www.hltv.org/matches/900/a-b"
        )

    async def test_plain_live_only_lists_active_matches_without_subscribing(self):
        module = _load_main_module()

        class Client:
            async def get_live_matches(self, min_stars=0):
                return []

            async def get_delayed_matches(self, min_stars=0):
                raise AssertionError("plain /live must not query delayed matches")

            async def get_matches(self, days=1, min_stars=0):
                raise AssertionError("plain /live must not query upcoming matches")

        class Event:
            message_str = "/live"
            unified_msg_origin = "group:1"

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def get_sender_name():
                return "Chiaki"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False
        plugin.min_stars = 0
        plugin.event_keywords = []
        plugin.max_items = 10
        plugin._ensure_live_watch_task = lambda: None

        with tempfile.TemporaryDirectory() as temp:
            plugin.live_subscriptions = module.LiveSubscriptionStore(
                Path(temp) / "subscriptions.json"
            )
            with patch.object(
                module, "render_live_card", return_value=Path("live.png")
            ):
                results = [result async for result in plugin.live(Event())]

            self.assertEqual(results, [("image", "live.png")])
            self.assertEqual(plugin.live_subscriptions.all(), [])

    async def test_live_team_subscribes_its_upcoming_match(self):
        module = _load_main_module()
        upcoming = {
            "id": "9001",
            "url": "https://www.hltv.org/matches/9001/test",
            "team1": "Fluxo",
            "team2": "fnatic",
            "event": "IEM Test",
            "rating": 3,
            "unix": int(module.time()) + 3600,
            "date": "09-08-2026",
            "time": "17:00",
            "live": False,
            "late": False,
        }

        class Client:
            async def get_live_matches(self, min_stars=0):
                return []

            async def get_matches(self, days=1, min_stars=0):
                return [upcoming]

        class Event:
            message_str = "/live FNC"
            unified_msg_origin = "group:1"

            @staticmethod
            def get_sender_id():
                return "42"

            @staticmethod
            def get_sender_name():
                return "Chiaki"

            @staticmethod
            def plain_result(text):
                return text

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False
        plugin._ensure_live_watch_task = lambda: None

        with tempfile.TemporaryDirectory() as temp:
            plugin.live_subscriptions = module.LiveSubscriptionStore(
                Path(temp) / "subscriptions.json"
            )
            results = [result async for result in plugin.live(Event())]

            self.assertEqual(len(results), 1)
            self.assertIn("已订阅这场比赛", results[0])
            item = plugin.live_subscriptions.all()[0]
            self.assertEqual(item["match_id"], "9001")
            self.assertTrue(item["pending_start"])

    async def test_slash_live_is_dispatched_as_a_shortcut(self):
        module = _load_main_module()

        class Event:
            message_str = "/live"
            is_at_or_wake_command = False

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.free_wake = True

        async def fake_live(_event):
            yield "shortcut"

        plugin.live = fake_live
        results = [result async for result in plugin.catch_hltv_messages(Event())]

        self.assertEqual(results, ["shortcut"])

    def test_live_team_filter_uses_short_and_chinese_aliases(self):
        module = _load_main_module()
        match = {"team1": "Natus Vincere", "team2": "Vitality"}

        for query in ("NAVI", "蜜蜂", "小蜜蜂"):
            with self.subTest(query=query):
                self.assertTrue(module.HltvPlugin._team_query_match(query, match))
        self.assertFalse(module.HltvPlugin._team_query_match("NIP", match))

    async def test_far_upcoming_subscription_is_not_polled_early(self):
        module = _load_main_module()
        now = int(module.time())

        class Store:
            def __init__(self):
                self.item = {
                    "match_id": "9001",
                    "url": "/matches/9001/test",
                    "umo": "group:1",
                    "user_id": "42",
                    "created_at": now,
                    "pending_start": True,
                    "start_unix": now + 3600,
                }

            def all(self):
                return [self.item]

            def remove(self, _item):
                raise AssertionError("future subscription must be kept")

        plugin = self._watch_plugin(module)
        plugin.live_subscriptions = Store()
        plugin.client = types.SimpleNamespace(get_match_snapshot=AsyncMock())

        await plugin._poll_live_subscriptions()

        self.assertEqual(plugin._opening_tasks, {})
        plugin.client.get_match_snapshot.assert_not_awaited()

    async def test_watch_loop_keeps_normal_poll_interval_while_waiting_for_map(self):
        module = _load_main_module()
        plugin = self._watch_plugin(module)
        plugin._poll_live_subscriptions = AsyncMock()

        sleep = AsyncMock(side_effect=asyncio.CancelledError)
        with patch.object(module.asyncio, "sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                await plugin._live_watch_loop()

        sleep.assert_awaited_once_with(45)

    async def test_cooldown_keeps_subscriptions_without_repeated_warnings(self):
        module = _load_main_module()
        item = {
            "match_id": "123", "url": "/matches/123/test",
            "umo": "group:1", "user_id": "42",
            "created_at": int(module.time()), "awaiting_map_start": True,
        }
        store = types.SimpleNamespace(
            all=lambda: [item], remove=AsyncMock(), update=AsyncMock()
        )
        plugin = self._watch_plugin(module)
        plugin.live_subscriptions = store
        plugin.client = types.SimpleNamespace(
            get_match_snapshot=AsyncMock(side_effect=module.HltvCooldown(900))
        )
        with patch.object(module.logger, "warning") as warning:
            for _ in range(5):
                await plugin._poll_live_subscriptions()
        warning.assert_not_called()
        self.assertEqual(plugin._opening_tasks, {})
        store.remove.assert_not_called()
        store.update.assert_not_called()

    async def test_rating_notices_send_at_and_image_in_one_chain(self):
        module = _load_main_module()
        snapshot = {
            "status": "finished",
            "best_of": "BO3",
            "team1": "FaZe",
            "team2": "Spirit",
            "event": "Test Event",
            "maps_score": "1:2",
            "rating_version": "3.0",
            "map_ratings": [
                {
                    "index": 3,
                    "map": "Ancient",
                    "score": "9:13",
                    "rating_version": "3.0",
                    "ratings": [{"team": "FaZe", "players": [{"nickname": "a", "rating": "1.10"}]}],
                }
            ],
            "ratings": [{"team": "FaZe", "players": [{"nickname": "a", "rating": "1.05"}]}],
        }

        class Client:
            async def get_match_snapshot(self, match_id, url, watch=False):
                return snapshot

        class Store:
            def __init__(self):
                self.item = {
                    "match_id": "123",
                    "url": "/matches/123/test",
                    "umo": "group:1",
                    "user_id": "42",
                    "user_name": "Chiaki",
                    "last_map_index": 3,
                    "sent_map_ratings": [],
                }
                self.removed = False

            def all(self):
                return [self.item]

            def contains(self, item):
                return not self.removed

            def update(self, item):
                self.item = item

            def remove(self, item):
                self.removed = True

        class Context:
            def __init__(self):
                self.sent = []

            async def send_message(self, umo, chain):
                self.sent.append((umo, chain.chain))
                return True

        plugin = self._watch_plugin(module)
        plugin.client = Client()
        plugin.context = Context()
        plugin.live_subscriptions = Store()
        plugin._rating_delay_seconds = lambda _event: 0

        with patch.object(
            module,
            "render_rating_card",
            side_effect=[Path("map-rating.png"), Path("match-rating.png")],
        ):
            await plugin._poll_live_subscriptions()

        self.assertEqual(len(plugin.context.sent), 2)
        self.assertEqual(
            [[kind for kind, _value in chain] for _umo, chain in plugin.context.sent],
            [["at", "text", "image"], ["at", "text", "image"]],
        )
        self.assertEqual(plugin.context.sent[0][1][-1], ("image", "map-rating.png"))
        self.assertEqual(plugin.context.sent[1][1][-1], ("image", "match-rating.png"))
        self.assertTrue(plugin.live_subscriptions.removed)

    async def test_bo1_sends_only_one_rating_image(self):
        module = _load_main_module()
        snapshot = {
            "status": "finished",
            "best_of": "BO1",
            "team1": "Team A",
            "team2": "Team B",
            "maps": [{"ordinal": 1, "finished": True}],
            "map_ratings": [
                {
                    "index": 1,
                    "map": "Nuke",
                    "score": "13:9",
                    "ratings": [{"team": "Team A", "players": [{"nickname": "a"}]}],
                }
            ],
            "ratings": [{"team": "Team A", "players": [{"nickname": "a"}]}],
        }

        class Client:
            async def get_match_snapshot(self, match_id, url, watch=False):
                return snapshot

        class Store:
            def __init__(self):
                self.item = {
                    "match_id": "123",
                    "url": "/matches/123/test",
                    "umo": "group:1",
                    "user_id": "42",
                    "last_map_index": 1,
                    "sent_map_ratings": [],
                }
                self.removed = False

            def all(self):
                return [self.item]

            def contains(self, item):
                return not self.removed

            def update(self, item):
                self.item = item

            def remove(self, item):
                self.removed = True

        class Context:
            def __init__(self):
                self.sent = []

            async def send_message(self, umo, chain):
                self.sent.append(chain.chain)
                return True

        plugin = self._watch_plugin(module)
        plugin.client = Client()
        plugin.context = Context()
        plugin.live_subscriptions = Store()
        plugin._rating_delay_seconds = lambda _event: 0

        with patch.object(module, "render_rating_card", return_value=Path("bo1.png")) as render:
            await plugin._poll_live_subscriptions()

        self.assertEqual(len(plugin.context.sent), 1)
        self.assertEqual(plugin.context.sent[0][-1], ("image", "bo1.png"))
        self.assertEqual(render.call_count, 1)
        self.assertTrue(plugin.live_subscriptions.removed)


class RankingStatsCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_stats_parser_uses_team_recent_event_id(self):
        module = _load_main_module()

        class Client:
            async def find_event_stats_candidates(self, _query):
                return [
                    {"title": "Dust2.us 猎鹰大师赛 S7", "score": 0.8},
                    {"title": "Dust2.us 猎鹰大师赛 S6", "score": 0.8},
                ]

            async def find_team(self, _name):
                return {
                    "title": "FaZe",
                    "recent": [
                        {"event": "Future Event", "event_id": "9999", "upcoming": True},
                        {
                            "event": "Digital Crusade DraculaN Season 7",
                            "event_id": "9312",
                            "upcoming": False,
                        },
                    ],
                }

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()

        selected, player, team, limit, reverse = await plugin._parse_stats_query(
            "FaZe 30 倒序"
        )

        self.assertEqual(selected["tt_id"], "csgo_tt_9312")
        self.assertEqual(player, "")
        self.assertEqual(team, "FaZe")
        self.assertEqual(limit, 30)
        self.assertTrue(reverse)

    async def test_stats_parser_reports_common_reverse_typo(self):
        module = _load_main_module()
        plugin = module.HltvPlugin.__new__(module.HltvPlugin)

        with self.assertRaises(module.HltvError) as caught:
            plugin._strip_stats_display_options("FaZe 30 倒叙")

        self.assertIn("应为「倒序」", str(caught.exception))

    async def test_stats_parser_keeps_trailing_number_in_event_title(self):
        module = _load_main_module()

        class Client:
            async def find_event_stats_candidates(self, query):
                if query == "Season 2":
                    return [{"title": "Season 2", "score": 1.0}]
                return []

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()

        selected, player, team, limit, reverse = await plugin._parse_stats_query(
            "Season 2 30"
        )

        self.assertEqual(selected["title"], "Season 2")
        self.assertEqual(player, "")
        self.assertEqual(team, "")
        self.assertEqual(limit, 30)
        self.assertFalse(reverse)

    def test_ranking_parser_accepts_count_in_either_position(self):
        module = _load_main_module()

        self.assertEqual(module.HltvPlugin._parse_ranking_query(""), ("", 30))
        self.assertEqual(
            module.HltvPlugin._parse_ranking_query("30 asia"), ("asia", 30)
        )
        self.assertEqual(
            module.HltvPlugin._parse_ranking_query("asia 30"), ("asia", 30)
        )
        self.assertEqual(
            module.HltvPlugin._parse_ranking_query("hltv 50"), ("hltv", 50)
        )

    def test_ranking_parser_rejects_out_of_range_count(self):
        module = _load_main_module()

        with self.assertRaises(module.HltvError) as caught:
            module.HltvPlugin._parse_ranking_query("200")

        self.assertIn("1-50", str(caught.exception))

    def test_stats_parser_accepts_one_hundred_items(self):
        module = _load_main_module()

        query, limit, reverse = module.HltvPlugin._strip_stats_display_options(
            "FaZe 100"
        )

        self.assertEqual((query, limit, reverse), ("FaZe", 100, False))

        with self.assertRaises(module.HltvError) as caught:
            module.HltvPlugin._strip_stats_display_options("101")

        self.assertIn("1-100", str(caught.exception))

    async def test_knowledge_ranking_accepts_count_and_region(self):
        module = _load_main_module()

        class Client:
            def __init__(self):
                self.region = None

            async def load_live_scores(self, _matches, _limit):
                return None

            async def get_vrs_ranking(self, region):
                self.region = region
                return [
                    {"rank": rank, "title": f"Team {rank}", "points": rank}
                    for rank in range(1, 51)
                ]

        client = Client()
        service = module.HltvKnowledgeService(
            client,
            max_items=10,
            default_days=1,
            live_score_loader=client.load_live_scores,
        )

        text = await service.query("ranking", "30 asia")

        self.assertEqual(client.region, "Asia")
        self.assertIn("#30 Team 30", text)
        self.assertNotIn("#31 Team 31", text)

    async def test_stats_command_matches_data_source_team_alias(self):
        module = _load_main_module()

        class Client:
            async def find_event_stats_candidates(self, _query):
                return []

            async def find_team(self, _name):
                return {
                    "title": "Natus Vincere",
                    "recent": [
                        {
                            "event": "Test Event",
                            "event_id": "123",
                            "upcoming": False,
                        }
                    ],
                }

            async def get_event_player_stats(self, _tt_id):
                return {
                    "event": {"title": "Test Event"},
                    "players": [
                        {"rank": "1", "nickname": "player", "team": "NAVI"}
                    ],
                }

        class Event:
            message_str = "/hltv stats 天生赢家 30"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.client = Client()
        plugin.send_waiting_tip = False

        with patch.object(
            module, "render_event_stats_card", return_value=Path("stats.png")
        ) as render:
            results = [result async for result in plugin.stats(Event())]

        self.assertEqual(results, [("image", "stats.png")])
        self.assertEqual(render.call_args.kwargs["team_name"], "NAVI")
        self.assertEqual(render.call_args.kwargs["max_items"], 30)

    async def test_stats_command_accepts_player_alias_and_keeps_image_highlight(self):
        module = _load_main_module()

        class Event:
            message_str = "/hltv stats Test Event 总监"

            @staticmethod
            def plain_result(text):
                return text

            @staticmethod
            def image_result(path):
                return ("image", path)

        plugin = module.HltvPlugin.__new__(module.HltvPlugin)
        plugin.send_waiting_tip = False
        plugin.client = types.SimpleNamespace(
            get_event_player_stats=AsyncMock(return_value={
                "event": {"title": "Test Event"},
                "players": [{"rank": 1, "nickname": "Twistzz"}],
            })
        )
        plugin._parse_stats_query = AsyncMock(return_value=(
            {"tt_id": "123"}, "总监", "", 30, False,
        ))
        with patch.object(module, "render_event_stats_card", return_value=Path("stats.png")) as render:
            results = [result async for result in plugin.stats(Event())]
        self.assertEqual(results, [("image", "stats.png")])
        self.assertEqual(render.call_args.kwargs["player_name"], "总监")


if __name__ == "__main__":
    unittest.main()
