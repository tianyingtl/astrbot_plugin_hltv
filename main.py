"""astrbot_plugin_hltv — HLTV 查询插件入口。

分层：
    main.py             指令注册、参数解析、翻译/推送编排（本文件）
    core/client.py      HLTV 数据访问（缓存、限流、自建解析器）
    core/formatter.py   数据 → 文本消息
    core/renderer.py    查询结果图片卡渲染
    core/subscriptions.py 直播提醒持久化与状态流转
    core/translator.py  微软翻译（免费 Edge 通道）
"""

import asyncio
import difflib
import math
import re
from datetime import timedelta
from time import time

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from .core import formatter
from .core.aliases import select_player, team_name_matches
from .core.client import (
    EVENTS_KEY,
    HOME_LIVE_KEY,
    MATCHES_RAW_KEY,
    NEWS_KEY,
    RANKING_HLTV_KEY,
    TEAM_ALIASES,
    TOP20_MIN_YEAR,
    VRS_REGIONS,
    HltvClient,
    HltvCooldown,
    HltvError,
    normalize_team_name,
    results_key,
    vrs_key,
)
from .core.knowledge import HltvKnowledgeService, match_team_query
from .core.renderer import (
    render_events_card,
    render_event_stats_card,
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
from .core.subscriptions import (
    LiveSubscriptionStore,
    SpoilerDelayStore,
    advance_subscription,
    normalize_event_name,
)
from .core.storage import migrate_legacy_data
from .core.translator import Translator

_REGION_CN = {"Asia": "亚洲", "Europe": "欧洲", "Americas": "美洲"}
_RANKING_DEFAULT_ITEMS = 30
_RANKING_MAX_ITEMS = 50
_STATS_DEFAULT_ITEMS = 30
_STATS_MAX_ITEMS = 100
_STATS_REVERSE_WORDS = {"倒序", "倒数", "reverse"}

# 全部子指令名与别名。新增子指令时同步维护，
# 用于拼错提示（未匹配到任何子指令时框架会静默，体验极差）
_KNOWN_SUBCOMMANDS = {
    "help", "帮助",
    "today", "今日", "今天", "今日赛程",
    "matches", "比赛", "大赛",
    "live", "直播",
    "results", "赛果", "结果",
    "ranking", "排名", "排行",
    "top20", "年度榜单",
    "events", "赛事",
    "stats", "数据", "选手数据",
    "team", "战队",
    "player", "选手",
    "rating", "评分",
    "news", "新闻",
    "sub", "订阅",
    "unsub", "退订", "取消订阅",
    "antijutou", "防剧透",
}


class HltvPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.max_items = int(config.get("max_items", 10))
        # HLTV 星级门槛（0-5）：只显示 ≥ 该星级的比赛，0 = 不过滤
        self.min_stars = max(0, min(int(config.get("min_stars", 1)), 5))
        # 大赛关键词白名单（空 = 不启用），对 matches / today 生效
        self.event_keywords = [
            str(k).strip().lower()
            for k in (config.get("event_keywords") or [])
            if str(k).strip()
        ]
        self.default_days = max(1, min(int(config.get("default_days", 1)), 7))
        self.send_waiting_tip = bool(config.get("send_waiting_tip", False))
        # 群里直接发 /hltv 指令即可响应,无需 @ 机器人或依赖全局唤醒前缀
        self.free_wake = bool(config.get("free_wake", True))
        self.translate_news = bool(config.get("translate_news", True))
        self.enable_push = bool(config.get("enable_push", False))
        self._push_hm = self._parse_push_time(str(config.get("push_time", "09:00")))
        # 展示用的时间取解析结果，配置串无效回退 09:00 时不给用户看原始串
        self.push_time = "{:02d}:{:02d}".format(*self._push_hm)
        self._push_task: asyncio.Task | None = None
        self.live_poll_interval = max(
            20, min(int(config.get("live_poll_interval", 45)), 300)
        )
        self._live_watch_task: asyncio.Task | None = None
        self._opening_tasks: dict[str, asyncio.Task] = {}
        self._live_notice_lock = asyncio.Lock()
        migrate_legacy_data()
        self.live_subscriptions = LiveSubscriptionStore()
        self.spoiler_delays = SpoilerDelayStore()
        self._live_selection_cache: dict[tuple[str, str], tuple[int, list[dict]]] = {}
        self._rating_selection_cache: dict[
            tuple[str, str], tuple[int, str, list[dict]]
        ] = {}

        self.client = HltvClient(
            proxy_list=[p for p in (config.get("proxy_list") or []) if p],
            timeout=int(config.get("timeout", 15)),
            max_retries=int(config.get("max_retries", 3)),
            tz=str(config.get("timezone", "Asia/Shanghai")),
            cache_ttl=int(config.get("cache_ttl", 300)),
        )
        self.translator = Translator(timeout=max(30, int(config.get("timeout", 15))))

    # ------------------------------------------------------------------ 工具

    @staticmethod
    def _parse_push_time(s: str) -> tuple[int, int]:
        try:
            h, m = str(s).strip().split(":")
            h, m = int(h), int(m)
            if 0 <= h <= 23 and 0 <= m <= 59:
                return h, m
        except (ValueError, AttributeError):
            pass
        logger.warning(f"[hltv] push_time {s!r} 格式无效（应为 HH:MM），已回退 09:00")
        return 9, 0

    @staticmethod
    def _rest_after(event: AstrMessageEvent, subcmds: set[str], fallback: str) -> str:
        """取消息中子指令（含别名）之后的整段文本。

        AstrBot 的 str 指令参数按空格只绑定一个词，这里从原始消息里把
        子指令后面的部分整体取出，让含空格的战队名/选手名也能查。
        """
        tokens = (event.message_str or "").split()
        for i, tok in enumerate(tokens):
            if tok.lower() in subcmds:
                rest = " ".join(tokens[i + 1 :]).strip()
                return rest or fallback
        return fallback

    @staticmethod
    def _team_query_match(query: str, m: dict) -> bool:
        return match_team_query(query, m)

    def _filter_by_event(self, matches: list[dict]) -> list[dict]:
        if not self.event_keywords:
            return matches
        return [
            m
            for m in matches
            if any(k in str(m.get("event", "")).lower() for k in self.event_keywords)
        ]

    def _waiting_tip(self, event: AstrMessageEvent, cache_key: str | None = None):
        """查询前的等待提示；结果已有缓存（秒回）时不发，免得连刷两条。"""
        if not self.send_waiting_tip:
            return None
        if cache_key is not None and self.client.is_fresh(cache_key):
            return None
        return event.plain_result("🔎 正在查询 HLTV，稍等…")

    @staticmethod
    def _sender_id(event: AstrMessageEvent) -> str:
        getter = getattr(event, "get_sender_id", None)
        return str(getter() or "") if callable(getter) else ""

    @staticmethod
    def _sender_name(event: AstrMessageEvent) -> str:
        getter = getattr(event, "get_sender_name", None)
        return str(getter() or "") if callable(getter) else ""

    @staticmethod
    def _format_minutes(minutes: float) -> str:
        value = round(float(minutes), 2)
        return str(int(value)) if value.is_integer() else f"{value:.2f}".rstrip("0").rstrip(".")

    @staticmethod
    def _top_live_events(matches: list[dict]) -> list[str]:
        events: dict[str, dict] = {}
        for match in matches:
            name = str(match.get("event") or "").strip()
            key = normalize_event_name(name)
            if not key:
                continue
            try:
                stars = int(match.get("rating") or 0)
            except (TypeError, ValueError):
                stars = 0
            current = events.setdefault(key, {"name": name, "stars": stars})
            current["stars"] = max(int(current["stars"]), stars)
        if not events:
            return []
        highest = max(int(item["stars"]) for item in events.values())
        return sorted(
            str(item["name"])
            for item in events.values()
            if int(item["stars"]) == highest
        )

    def _rating_delay_seconds(self, event: object) -> float:
        store = getattr(self, "spoiler_delays", None)
        extra = store.get_extra_minutes(event) if store else 0.0
        return extra * 60.0

    @staticmethod
    def _parse_spoiler_minutes(value: str) -> float | None:
        match = re.fullmatch(
            r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)",
            str(value or "").strip(),
        )
        if not match:
            return None
        number = float(match.group(0))
        return number if math.isfinite(number) else None

    def _ensure_live_watch_task(self) -> None:
        if self._live_watch_task is None or self._live_watch_task.done():
            self._live_watch_task = asyncio.create_task(self._live_watch_loop())

    @staticmethod
    def _has_cjk(text: str) -> bool:
        return bool(re.search(r"[\u3400-\u9fff]", str(text)))

    @classmethod
    def _is_chinese_translation(cls, source: str, translated: str) -> bool:
        source, translated = str(source).strip(), str(translated).strip()
        if not source:
            return True
        if cls._has_cjk(source):
            return True
        return translated != source and cls._has_cjk(translated)

    async def _translate_to_chinese(self, texts: list[str]) -> list[str]:
        """翻译失败时重试一次；只把确实含中文的结果视为成功。"""
        source = [str(text) for text in texts]
        translated = await self.translator.translate(source)
        unresolved = [
            index
            for index, (raw, zh) in enumerate(zip(source, translated))
            if raw.strip() and not self._is_chinese_translation(raw, zh)
        ]
        if unresolved:
            retried = await self.translator.translate([source[index] for index in unresolved])
            for index, zh in zip(unresolved, retried):
                if self._is_chinese_translation(source[index], zh):
                    translated[index] = zh
        return translated

    async def _fetch_today_view(self) -> tuple[list[dict], str]:
        """今日赛程 + 空结果自动回退：配置了星级/关键词过滤但过滤后为空时，
        改用不过滤的全量再展示一次，并附说明，而不是只回一句"没有比赛"。"""
        data = self._filter_by_event(
            await self.client.get_today_matches(min_stars=self.min_stars)
        )
        note = ""
        if not data and (self.min_stars > 0 or self.event_keywords):
            alt = await self.client.get_today_matches(min_stars=0)
            if alt:
                data, note = alt, "（今日无符合大赛条件的比赛，已显示全部场次）"
        return data, note

    @staticmethod
    async def _image_or_text(
        event: AstrMessageEvent,
        renderer,
        fallback: str,
        *args,
        log_name: str,
        **kwargs,
    ):
        try:
            card = await asyncio.to_thread(renderer, *args, **kwargs)
            return event.image_result(str(card))
        except Exception as e:
            logger.warning(f"[hltv] {log_name}渲染失败，回退文本: {e!r}")
            return event.plain_result(fallback)

    def _limit_items(self, items: list[dict]) -> list[dict]:
        return items[: self.max_items] if self.max_items > 0 else items

    async def _fetch_live_scores(
        self, matches: list[dict], limit: int, *, detailed: bool = False
    ) -> tuple[list[tuple[dict, dict]], int]:
        scored = []
        failures = 0
        for match in matches[:limit]:
            try:
                if detailed and callable(getattr(self.client, "get_match_snapshot", None)):
                    try:
                        snapshot = await self.client.get_match_snapshot(
                            match.get("id"), match.get("url", ""), watch=True
                        )
                    except HltvError as e:
                        logger.warning(
                            f"[hltv] 获取单场详情失败({match.get('id')})，"
                            f"回退直播快照: {e}"
                        )
                        snapshot = await self.client.get_live_snapshot(match)
                else:
                    snapshot = await self.client.get_live_snapshot(match)
            except HltvError as e:
                failures += 1
                logger.warning(f"[hltv] 获取比分失败({match.get('id')}): {e}")
                continue
            match.update(snapshot)
            scored.append((match, snapshot))
        return scored, failures

    @staticmethod
    def _parse_live_indexes(value: str) -> list[int] | None:
        tokens = str(value).split()
        if not tokens or not all(token.isdigit() for token in tokens):
            return None
        return list(dict.fromkeys(int(token) for token in tokens))

    @staticmethod
    def _parse_rating_query(value: str) -> tuple[str, int, int]:
        """解析 /hltv rating <战队> [比赛序号] [地图序号]。"""
        tokens = str(value or "").split()
        match_index = map_index = 0
        if tokens and tokens[-1].isdigit():
            map_index = int(tokens.pop())
            if tokens and tokens[-1].isdigit():
                match_index = int(tokens.pop())
            else:
                match_index, map_index = map_index, 0
        return " ".join(tokens).strip(), match_index, map_index

    @staticmethod
    def _parse_ranking_query(value: str) -> tuple[str, int]:
        kinds: list[str] = []
        counts: list[int] = []
        for token in str(value or "").split():
            if token.isdigit():
                number = int(token)
                if not 1 <= number <= _RANKING_MAX_ITEMS:
                    raise HltvError(
                        f"排名条数范围为 1-{_RANKING_MAX_ITEMS}，"
                        f"默认 {_RANKING_DEFAULT_ITEMS}。"
                    )
                counts.append(number)
            else:
                kinds.append(token.casefold())
        if len(kinds) > 1 or len(counts) > 1:
            raise HltvError(
                "用法：/hltv ranking [条数] [地区|hltv]\n"
                "条数和地区顺序可以交换，例如：/hltv ranking 30 asia "
                "或 /hltv ranking asia 30。"
            )
        return kinds[0] if kinds else "", counts[0] if counts else _RANKING_DEFAULT_ITEMS

    async def _collect_rating_matches(self, name: str) -> list[dict]:
        candidates: list[dict] = []
        seen: set[str] = set()

        def append(match: dict, source: str):
            if match.get("upcoming"):
                source = "upcoming"
            match_id = str(match.get("id") or match.get("match_id") or "")
            url = str(match.get("url") or "")
            if not match_id or not url:
                return
            if match_id in seen:
                return
            seen.add(match_id)
            candidates.append(
                {
                    "id": match_id,
                    "url": url,
                    "team1": str(match.get("team1") or "?"),
                    "team2": str(match.get("team2") or "?"),
                    "score1": match.get("score1", ""),
                    "score2": match.get("score2", ""),
                    "maps_score": str(match.get("maps_score") or ""),
                    "event": str(
                        match.get("event")
                        or ("HLTV 战队页" if source in {"team_page", "upcoming"} else "")
                    ),
                    "date": str(match.get("date") or ""),
                    "source": source,
                }
            )

        subscriptions = getattr(self, "live_subscriptions", None)
        for item in (subscriptions.all() if subscriptions else []):
            if not item.get("pending_start") and self._team_query_match(name, item):
                append(item, "subscription")

        errors: list[HltvError] = []
        try:
            for match in await self.client.get_live_matches():
                if self._team_query_match(name, match):
                    append(match, "live")
        except HltvError as e:
            errors.append(e)

        find_team = getattr(self.client, "find_team", None)
        if find_team is not None:
            try:
                team = await find_team(name)
                for match in team.get("recent") or []:
                    if self._team_query_match(name, match):
                        append(match, "team_page")
            except HltvError as e:
                errors.append(e)

        try:
            for match in await self.client.get_results(days=7):
                if self._team_query_match(name, match):
                    append(match, "result")
        except HltvError as e:
            if not candidates:
                raise e
        if not candidates and errors:
            raise errors[0]

        limit = self.max_items if self.max_items > 0 else len(candidates)
        return candidates[:limit]

    @staticmethod
    def _format_rating_matches(name: str, matches: list[dict]) -> str:
        lines = [f"📊 {name} 可回看 Rating 的近期比赛"]
        for index, match in enumerate(matches, start=1):
            status = {
                "subscription": "追踪中",
                "live": "LIVE",
                "team_page": "近期比赛",
                "upcoming": "待开赛",
                "result": "已结束",
            }.get(str(match.get("source")), "已结束")
            if match.get("maps_score"):
                score = str(match["maps_score"])
            else:
                score = (
                    f"{match.get('score1', '?')}:{match.get('score2', '?')}"
                    if str(match.get("score1", "")).strip()
                    else "vs"
                )
            date = f"  {match['date']}" if match.get("date") else ""
            lines.append(
                f"{index}. [{status}] {match['team1']} {score} {match['team2']}"
                f"{date}\n   {match.get('event') or '赛事未知'}"
            )
        lines.append(
            f"\n查看某场全部 Rating：/hltv rating {name} 比赛序号\n"
            f"只看某场某一图：/hltv rating {name} 比赛序号 地图序号\n"
            "也可以直接发送：/hltv rating 比赛序号 [地图序号]"
        )
        return "\n".join(lines)

    def _remember_rating_selection(
        self, event: AstrMessageEvent, name: str, matches: list[dict]
    ) -> None:
        user_id = self._sender_id(event)
        umo = str(getattr(event, "unified_msg_origin", ""))
        if user_id and umo:
            self._rating_selection_cache[(umo, user_id)] = (
                int(time()),
                name,
                [dict(match) for match in matches],
            )

    def _get_rating_selection(self, event: AstrMessageEvent) -> tuple[str, list[dict]]:
        user_id = self._sender_id(event)
        umo = str(getattr(event, "unified_msg_origin", ""))
        cached = self._rating_selection_cache.get((umo, user_id))
        if cached is None:
            return "", []
        created_at, name, matches = cached
        if int(time()) - created_at > 5 * 60:
            self._rating_selection_cache.pop((umo, user_id), None)
            return "", []
        return name, [dict(match) for match in matches]

    @staticmethod
    def _unique_stats_candidate(candidates: list[dict]) -> dict | None:
        if not candidates:
            return None
        best = candidates[0]
        best_score = float(best.get("score") or 0)
        if best_score < 0.72:
            return None
        if len(candidates) == 1:
            return best
        second_score = float(candidates[1].get("score") or 0)
        if best_score == 1.0 or best_score - second_score >= 0.10:
            return best
        return None

    @staticmethod
    def _strip_stats_display_options(value: str) -> tuple[str, int | None, bool]:
        clean: list[str]
        reverse = False
        clean, reverse = HltvPlugin._strip_stats_reverse_words(value)
        tokens = clean.split()
        limit = None
        if tokens and re.fullmatch(r"\d+", tokens[-1]):
            number = int(tokens[-1])
            if 1 <= number <= _STATS_MAX_ITEMS:
                limit = number
                tokens.pop()
            elif len(tokens) == 1:
                raise HltvError(
                    f"榜单条数范围为 1-{_STATS_MAX_ITEMS}，默认 {_STATS_DEFAULT_ITEMS}。"
                )
        return " ".join(tokens), limit, reverse

    @staticmethod
    def _strip_stats_reverse_words(value: str) -> tuple[str, bool]:
        clean: list[str] = []
        reverse = False
        for token in str(value or "").split():
            lowered = token.casefold()
            if lowered in _STATS_REVERSE_WORDS:
                reverse = True
                continue
            if token == "倒叙":
                raise HltvError("参数「倒叙」写错了，应为「倒序」。例如：/hltv stats FaZe 30 倒序")
            clean.append(token)
        return " ".join(clean), reverse

    @staticmethod
    def _is_exact_team_query(query: str, team: dict) -> bool:
        normalized = normalize_team_name(query)
        canonical = TEAM_ALIASES.get(normalized, "")
        query_names = {normalized, normalize_team_name(canonical)}
        title = normalize_team_name(team.get("title"))
        team_names = {title, normalize_team_name(TEAM_ALIASES.get(title, ""))} - {""}
        return bool(normalized and query_names & team_names)

    async def _team_event_stats_candidate(self, query: str) -> dict | None:
        try:
            team = await self.client.find_team(query)
        except HltvError:
            return None
        if not self._is_exact_team_query(query, team):
            return None
        match = next(
            (
                item
                for item in team.get("recent") or []
                if not item.get("upcoming")
                and item.get("event_id")
                and str(item.get("event") or "").strip()
            ),
            None,
        )
        if match is None:
            raise HltvError(
                f"「{team.get('title') or query}」最近 5 场里没有已开赛且带赛事信息的比赛，"
                "可以先等数据同步，或直接用赛事名：/hltv stats <赛事名>。"
            )
        return {
            "tt_id": f"csgo_tt_{match['event_id']}",
            "title": str(match.get("event") or ""),
            "team_title": str(team.get("title") or query),
            "team_names": [
                name
                for name in (
                    str(team.get("title") or ""),
                    query,
                    TEAM_ALIASES.get(normalize_team_name(query), ""),
                )
                if name
            ],
            "title_zh": "",
            "start_date": "",
            "end_date": "",
            "status": "",
        }

    async def _parse_stats_query(
        self, raw: str
    ) -> tuple[dict, str, str, int, bool]:
        raw = str(raw or "").strip()
        if not raw:
            return (
                await self.client.current_event_stats_candidate(),
                "",
                "",
                _STATS_DEFAULT_ITEMS,
                False,
            )

        event_query_base, _ = self._strip_stats_reverse_words(raw)
        query, explicit_limit, reverse = self._strip_stats_display_options(raw)
        if not query:
            return (
                await self.client.current_event_stats_candidate(),
                "",
                "",
                explicit_limit or _STATS_DEFAULT_ITEMS,
                reverse,
            )

        ambiguous: list[dict] = []
        last_error: HltvError | None = None
        query_tokens = event_query_base.split()
        for end in range(len(query_tokens), 0, -1):
            event_query = " ".join(query_tokens[:end])
            try:
                candidates = await self.client.find_event_stats_candidates(event_query)
            except HltvError as e:
                last_error = e
                continue
            selected = self._unique_stats_candidate(candidates)
            if selected is not None:
                player_query, player_limit, player_reverse = (
                    self._strip_stats_display_options(" ".join(query_tokens[end:]))
                )
                return (
                    selected,
                    player_query,
                    "",
                    player_limit or explicit_limit or _STATS_DEFAULT_ITEMS,
                    reverse or player_reverse,
                )
            if candidates and (
                not ambiguous
                or float(candidates[0].get("score") or 0)
                > float(ambiguous[0].get("score") or 0)
            ):
                ambiguous = candidates
        team_candidate = await self._team_event_stats_candidate(query)
        if team_candidate is not None:
            return (
                team_candidate,
                "",
                str(team_candidate.get("team_title") or query),
                explicit_limit or _STATS_DEFAULT_ITEMS,
                reverse,
            )
        if ambiguous:
            listing = "\n".join(
                f"- {item.get('title')}（{item.get('start_date', '?')} ~ {item.get('end_date', '?')}）"
                for item in ambiguous[:5]
            )
            raise HltvError(
                f"「{raw}」匹配到多个赛事，请写完整一点：\n{listing}"
            )
        if last_error is not None:
            raise last_error
        if len(query.split()) > 1:
            raise HltvError(
                "没匹配到唯一赛事或战队。示例：\n"
                "/hltv stats FaZe\n"
                "/hltv stats IEM Cologne NiKo\n"
                "/hltv stats FaZe 30 倒序"
            )
        auto = await self.client.current_event_stats_candidate()
        return (
            auto,
            query,
            "",
            explicit_limit or _STATS_DEFAULT_ITEMS,
            reverse,
        )

    def _remember_live_selection(
        self, event: AstrMessageEvent, matches: list[dict]
    ) -> None:
        user_id = self._sender_id(event)
        umo = str(getattr(event, "unified_msg_origin", ""))
        if user_id and umo:
            self._live_selection_cache[(umo, user_id)] = (
                int(time()),
                [dict(match) for match in matches],
            )

    def _get_live_selection(self, event: AstrMessageEvent) -> list[dict]:
        user_id = self._sender_id(event)
        umo = str(getattr(event, "unified_msg_origin", ""))
        cached = self._live_selection_cache.get((umo, user_id))
        if cached is None:
            return []
        created_at, matches = cached
        if int(time()) - created_at > 5 * 60:
            self._live_selection_cache.pop((umo, user_id), None)
            return []
        return [dict(match) for match in matches]

    async def _subscribe_live_matches(
        self,
        event: AstrMessageEvent,
        matches: list[dict],
        limit: int,
        *,
        detailed: bool = False,
    ) -> tuple[int, int, int, list[tuple[dict, dict]]]:
        scored, failures = await self._fetch_live_scores(
            matches, limit, detailed=detailed
        )
        watched = already_watching = 0
        missed_ratings: list[tuple[dict, dict]] = []
        sender_id = self._sender_id(event)
        sender_name = self._sender_name(event)
        umo = str(getattr(event, "unified_msg_origin", ""))
        for match, snapshot in scored:
            try:
                if not sender_id:
                    continue
                added = self.live_subscriptions.add(
                    match,
                    snapshot,
                    umo=umo,
                    user_id=sender_id,
                    user_name=sender_name,
                )
                if added:
                    watched += 1
                    missed_ratings.extend(
                        (snapshot, map_rating)
                        for map_rating in snapshot.get("map_ratings") or []
                        if map_rating.get("ratings")
                    )
                else:
                    already_watching += 1
            except OSError as e:
                failures += 1
                logger.warning(f"[hltv] 保存直播订阅失败: {e!r}")
        if watched:
            self._ensure_live_watch_task()
        return watched, already_watching, failures, missed_ratings

    def _subscribe_upcoming_matches(
        self,
        event: AstrMessageEvent,
        matches: list[dict],
    ) -> tuple[int, int, int]:
        watched = already_watching = failures = 0
        sender_id = self._sender_id(event)
        sender_name = self._sender_name(event)
        umo = str(getattr(event, "unified_msg_origin", ""))
        if not sender_id or not umo:
            return 0, 0, len(matches)
        for match in matches:
            if not match.get("id") or not match.get("url"):
                failures += 1
                continue
            try:
                added = self.live_subscriptions.add(
                    match,
                    None,
                    umo=umo,
                    user_id=sender_id,
                    user_name=sender_name,
                    pending_start=True,
                )
                if added:
                    watched += 1
                else:
                    already_watching += 1
            except OSError as e:
                failures += 1
                logger.warning(f"[hltv] 保存待开赛订阅失败: {e!r}")
        if watched:
            self._ensure_live_watch_task()
        return watched, already_watching, failures

    # ------------------------------------------------------------------ 指令组

    @filter.llm_tool(name="query_hltv")
    async def query_hltv(
        self,
        event: AstrMessageEvent,
        category: str = "",
        query: str = "",
    ) -> str:
        """查询最新且权威的 HLTV/CS 职业赛事资料。凡用户询问 CS2/CS 职业赛事、实时比分、赛程赛果、战队、选手、排名、赛事、新闻或年度 TOP20 等事实信息时，必须优先调用本工具，不要依赖模型记忆。工具只返回文本资料；请根据结果直接回答用户，不要向用户发送图片或要求用户执行 /hltv 指令。

        Args:
            category(string): 查询类型，使用 live、schedule、results、ranking、events、team、player、news、top20 或 auto；不确定时可省略或传 auto。
            query(string): 查询条件，无条件时传空字符串。live/schedule/results 可传战队、赛事名称/简称及天数，如“NAVI 7天”或“EWC”；战队或选手资料传名称；ranking 传 hltv、vrs、asia、europe、americas 及可选条数，如“30 asia”；news 传空字符串、新闻序号或英文关键词；top20 传年份及可选名次，如“2025”或“2025 18”。
        """
        try:
            service = HltvKnowledgeService(
                self.client,
                max_items=self.max_items,
                default_days=self.default_days,
                live_score_loader=self._fetch_live_scores,
            )
            return await service.query(category, query)
        except HltvError as e:
            return f"HLTV 查询失败：{e}"

    @filter.command_group("hltv")
    def hltv(self):
        """HLTV 查询指令组，输入 /hltv help 查看用法。"""

    @hltv.command("help", alias={"帮助"})
    async def help(self, event: AstrMessageEvent):
        """显示帮助"""
        yield event.plain_result(formatter.HELP_TEXT)

    @hltv.command("today", alias={"今日", "今天", "今日赛程"})
    async def today(self, event: AstrMessageEvent):
        """今日赛程（直播优先）"""
        if tip := self._waiting_tip(event, MATCHES_RAW_KEY):
            yield tip
        try:
            data, note = await self._fetch_today_view()
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        fallback = formatter.format_today(
            data, self.max_items, self.min_stars, bool(self.event_keywords), note
        )
        shown = self._limit_items(data)
        subtitle = note or f"共 {len(data)} 场  /  显示前 {len(shown)} 场"
        yield await self._image_or_text(
            event,
            render_matches_card,
            fallback,
            shown,
            "今日赛程",
            subtitle=subtitle,
            log_name="今日赛程卡片",
        )

    @hltv.command("matches", alias={"比赛", "大赛"})
    async def matches(self, event: AstrMessageEvent, days: int = 0):
        """近期大赛，可带天数"""
        days = days if days > 0 else self.default_days
        days = min(days, 7)
        if tip := self._waiting_tip(event, MATCHES_RAW_KEY):
            yield tip
        try:
            data = self._filter_by_event(
                await self.client.get_matches(days=days, min_stars=self.min_stars)
            )
            note = ""
            if not data and (self.min_stars > 0 or self.event_keywords):
                alt = await self.client.get_matches(days=days, min_stars=0)
                if alt:
                    data, note = alt, "（该时段无符合大赛条件的比赛，已显示全部场次）"
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        fallback = formatter.format_matches(
            data, days, self.max_items, self.min_stars, bool(self.event_keywords), note
        )
        shown = self._limit_items(data)
        subtitle = note or f"共 {len(data)} 场  /  显示前 {len(shown)} 场"
        yield await self._image_or_text(
            event,
            render_matches_card,
            fallback,
            shown,
            f"近 {days} 天赛程",
            subtitle=subtitle,
            log_name="赛程卡片",
        )

    @hltv.command("live", alias={"直播"})
    async def live(self, event: AstrMessageEvent, name: str = ""):
        """正在进行的比赛（默认只看大赛，带比分）；可带队名只看该队"""
        name = self._rest_after(event, {"live", "/live", "直播"}, name)
        if name.lower() in {"cancel", "取消", "退订", "取消订阅"}:
            removed = self.live_subscriptions.remove_user(
                str(event.unified_msg_origin), self._sender_id(event)
            )
            message = (
                f"已取消 {removed} 场直播提醒。"
                if removed
                else "当前没有你的直播提醒。"
            )
            yield event.plain_result(message)
            return
        indexes = self._parse_live_indexes(name)
        if indexes is not None:
            if not self._sender_id(event):
                yield event.plain_result("当前平台未提供用户 ID，无法建立 @ 提醒。")
                return
            shown = self._get_live_selection(event)
            if not shown:
                yield event.plain_result(
                    "订阅编号已过期或尚未生成，请先发送 /live 获取当前列表。"
                )
                return
            if any(index <= 0 or index > len(shown) for index in indexes):
                yield event.plain_result(
                    f"当前卡片只有 1-{len(shown)} 号比赛，请按卡片序号重新选择。"
                )
                return
            selected = [shown[index - 1] for index in indexes]
            watched, already_watching, failures, missed_ratings = (
                await self._subscribe_live_matches(event, selected, len(selected))
            )
            lines = []
            if watched:
                lines.append(f"已订阅 {watched} 场：")
            elif already_watching:
                lines.append(f"所选 {already_watching} 场均已在监听：")
            else:
                lines.append("未能建立直播订阅。")
            lines.extend(
                f"{index}. {match.get('team1') or '?'} vs {match.get('team2') or '?'}"
                for index, match in zip(indexes, selected)
            )
            if failures:
                lines.append(f"另有 {failures} 场比分读取或订阅保存失败，请稍后重试。")
            if already_watching and watched:
                lines.append(f"另有 {already_watching} 场已在监听，无需重复订阅。")
            if watched or already_watching:
                lines.append(
                    "每张地图结束后会推送该图 Rating；新地图开始和整场完赛时也会 @ 你。"
                )
                if missed_ratings:
                    lines.append("已打完的地图 Rating 随后发出。")
            yield event.plain_result("\n".join(lines))
            for snapshot, map_rating in missed_ratings:
                yield await self._image_or_text(
                    event,
                    render_rating_card,
                    formatter.format_map_rating(snapshot, map_rating),
                    snapshot,
                    map_rating=map_rating,
                    log_name="订阅补发 Rating 卡片",
                )
            return
        if tip := self._waiting_tip(event, HOME_LIVE_KEY):
            yield tip
        if name:
            # 指定战队：不做星级/关键词过滤——用户点名要看的队就该给结果
            try:
                mine = [
                    m
                    for m in await self.client.get_live_matches()
                    if self._team_query_match(name, m)
                ]
                upcoming = None
                if not mine:
                    upcoming = next(
                        (
                            m
                            for m in await self.client.get_matches(days=1)
                            if self._team_query_match(name, m)
                        ),
                        None,
                    )
            except HltvError as e:
                yield event.plain_result(str(e))
                return
            watched, already_watching, subscription_failures, missed_ratings = (
                await self._subscribe_live_matches(event, mine, 2, detailed=True)
            )
            if mine:
                text = formatter.format_live_detail(mine[0])
                footer = ""
                if watched:
                    footer = (
                        f"已订阅 {watched} 场：逐图 Rating、新地图开始和完赛 Rating 会 @ 你。"
                    )
                    text += f"\n\n{footer}"
                elif already_watching:
                    footer = "这场比赛已在监听；逐图 Rating、新地图开始和完赛时会 @ 你。"
                    text += f"\n\n{footer}"
                if not self._sender_id(event):
                    footer = "当前平台未提供用户 ID，无法建立 @ 提醒。"
                    text += f"\n\n{footer}"
                elif subscription_failures:
                    footer = (
                        f"有 {subscription_failures} 场详情获取或订阅保存失败，"
                        "未建立提醒，请稍后重试。"
                    )
                    text += f"\n\n{footer}"
                yield await self._image_or_text(
                    event,
                    render_live_detail_card,
                    text,
                    mine[0],
                    footer=footer,
                    log_name="单场直播详情卡片",
                )
                for snapshot, map_rating in missed_ratings:
                    yield await self._image_or_text(
                        event,
                        render_rating_card,
                        formatter.format_map_rating(snapshot, map_rating),
                        snapshot,
                        map_rating=map_rating,
                        log_name="订阅补发 Rating 卡片",
                    )
            else:
                text = formatter.format_team_not_live(name, upcoming)
                if upcoming:
                    if not self._sender_id(event):
                        text += "\n当前平台未提供用户 ID，无法建立开赛 @ 提醒。"
                    else:
                        pending, existing, failures = self._subscribe_upcoming_matches(
                            event, [upcoming]
                        )
                        if pending:
                            text += "\n已订阅这场比赛，图一正式开始后会 @ 你。"
                        elif existing:
                            text += "\n这场待开赛比赛已在监听，图一开始后会 @ 你。"
                        elif failures:
                            text += "\n订阅保存失败，请稍后重试。"
                yield event.plain_result(text)
            return
        try:
            data = self._filter_by_event(
                await self.client.get_live_matches(min_stars=self.min_stars)
            )
            note = ""
            if not data and (self.min_stars > 0 or self.event_keywords):
                alt = await self.client.get_live_matches()
                if alt:
                    data, note = alt, "（当前无大赛直播，已显示全部场次）"
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        shown = data[:4]
        await self._fetch_live_scores(shown, 4)
        fallback = formatter.format_live(shown, note)
        if data:
            self._remember_live_selection(event, shown)
            footer_parts = []
            if len(data) > len(shown):
                footer_parts.append(f"另有 {len(data) - len(shown)} 场未显示")
            footer = "  |  ".join(footer_parts)
            if footer:
                fallback += f"\n\n{footer}"
            yield await self._image_or_text(
                event,
                render_live_card,
                fallback,
                shown,
                note=note,
                footer=footer,
                log_name="直播卡片",
            )
            if self._sender_id(event):
                yield event.plain_result(
                    "想订阅比赛：发送 /hltv live 1 2 3（数字对应卡片序号，可多选）\n"
                    "想看某场实时战绩或订阅指定战队：发送 /hltv live 战队名"
                )
        else:
            yield await self._image_or_text(
                event,
                render_live_card,
                fallback,
                [],
                log_name="直播卡片",
            )

    @hltv.command("rating", alias={"评分"})
    async def rating(self, event: AstrMessageEvent, name: str = ""):
        """按战队回看近期比赛 Rating；两个序号分别是比赛和地图"""
        raw = self._rest_after(event, {"rating", "评分"}, name)
        team_name, match_index, map_index = self._parse_rating_query(raw)
        if not raw:
            yield event.plain_result(
                "用法：/hltv rating <战队> [比赛序号] [地图序号]\n"
                "先列比赛，再用序号回看；例如 /hltv rating Spirit 1 1 表示第 1 场第 1 图。"
            )
            return
        if match_index < 0 or map_index < 0:
            yield event.plain_result("比赛序号和地图序号都必须是正整数。")
            return

        if team_name:
            try:
                matches = await self._collect_rating_matches(team_name)
            except HltvError as e:
                yield event.plain_result(str(e))
                return
            if not matches:
                yield event.plain_result(
                    f"「{team_name}」近 7 天没有找到可回看 Rating 的比赛。"
                )
                return
            self._remember_rating_selection(event, team_name, matches)
        else:
            team_name, matches = self._get_rating_selection(event)
            if not matches:
                yield event.plain_result(
                    "评分序号已过期或尚未生成，请先发送 /hltv rating 战队名。"
                )
                return

        if not 1 <= match_index <= len(matches):
            if match_index == 0 and map_index == 0 and not raw.split()[-1].isdigit():
                yield event.plain_result(self._format_rating_matches(team_name, matches))
                return
            yield event.plain_result(
                f"比赛序号范围是 1-{len(matches)}。\n"
                f"可重新列表：/hltv rating {team_name}"
            )
            return
        selected = matches[match_index - 1]
        if selected.get("source") == "upcoming":
            yield event.plain_result(
                "这场比赛还没开赛，暂无 Rating。\n"
                f"可用 /hltv live {team_name} 订阅开赛和逐图提醒。"
            )
            return
        try:
            snapshot = await self.client.get_match_snapshot(
                selected["id"], selected["url"]
            )
        except HltvError as e:
            yield event.plain_result(str(e))
            return

        map_ratings = list(snapshot.get("map_ratings") or [])
        available = {
            int(item.get("index") or 0)
            for item in map_ratings
            if int(item.get("index") or 0) > 0 and item.get("ratings")
        }
        if map_index:
            map_total = len(snapshot.get("maps") or []) or len(map_ratings)
            if not 1 <= map_index <= map_total:
                yield event.plain_result(f"这场比赛只有 1-{map_total} 张地图。")
                return
            chosen = next(
                (item for item in map_ratings if int(item.get("index") or 0) == map_index),
                None,
            )
            if chosen is None or not chosen.get("ratings"):
                ready = ", ".join(str(index) for index in sorted(available)) or "暂无"
                yield event.plain_result(
                    f"HLTV 还没同步第 {map_index} 图 Rating。\n"
                    f"当前可看：第 {ready} 图"
                )
                return
            yield await self._image_or_text(
                event,
                render_rating_card,
                formatter.format_map_rating(snapshot, chosen),
                snapshot,
                map_rating=chosen,
                log_name="单图 Rating 卡片",
            )
            return

        if not map_ratings and not snapshot.get("ratings"):
            yield event.plain_result(
                "这场比赛的 HLTV Rating 还没同步，稍后再试。"
            )
            return

        best_of = str(snapshot.get("best_of") or "").upper()
        if best_of == "BO1" and map_ratings:
            chosen = map_ratings[0]
            yield await self._image_or_text(
                event,
                render_rating_card,
                formatter.format_map_rating(snapshot, chosen),
                snapshot,
                map_rating=chosen,
                log_name="BO1 Rating 卡片",
            )
            return

        for chosen in map_ratings:
            if not chosen.get("ratings"):
                continue
            yield await self._image_or_text(
                event,
                render_rating_card,
                formatter.format_map_rating(snapshot, chosen),
                snapshot,
                map_rating=chosen,
                log_name="单图 Rating 卡片",
            )
        if snapshot.get("status") == "finished" and snapshot.get("ratings"):
            yield await self._image_or_text(
                event,
                render_rating_card,
                formatter.format_match_finished(snapshot),
                snapshot,
                log_name="整场 Rating 卡片",
            )

    @hltv.command("stats", alias={"数据", "选手数据"})
    async def stats(self, event: AstrMessageEvent, name: str = ""):
        """赛事内选手数据榜；支持战队视角、条数和倒序"""
        raw = self._rest_after(event, {"stats", "数据", "选手数据"}, name)
        try:
            selected_event, player_name, team_name, limit, reverse = (
                await self._parse_stats_query(raw)
            )
        except HltvError as e:
            yield event.plain_result(str(e))
            return

        cache_key = f"event_stats:{selected_event.get('tt_id')}"
        if tip := self._waiting_tip(event, cache_key):
            yield tip
        try:
            result = await self.client.get_event_player_stats(
                str(selected_event.get("tt_id"))
            )
        except HltvError as e:
            yield event.plain_result(str(e))
            return

        players = list(result.get("players") or [])
        if player_name:
            if select_player(player_name, players) is None:
                event_title = (
                    result.get("event", {}).get("title_zh")
                    or result.get("event", {}).get("title")
                    or "当前赛事"
                )
                yield event.plain_result(
                    f"「{player_name}」不在「{event_title}」的选手数据榜中，"
                    "可能尚未出场或数据还未同步。"
                )
                return
        if team_name:
            team_candidates = [
                str(name)
                for name in selected_event.get("team_names")
                or [team_name]
                if str(name).strip()
            ]
            matched_team = next(
                (
                    str(item.get("team"))
                    for item in players
                    if any(
                        team_name_matches(candidate, item.get("team"))
                        for candidate in team_candidates
                    )
                ),
                "",
            )
            if not matched_team:
                event_title = (
                    result.get("event", {}).get("title_zh")
                    or result.get("event", {}).get("title")
                    or "当前赛事"
                )
                yield event.plain_result(
                    f"「{team_name}」的选手不在「{event_title}」的数据榜中，"
                    "可能数据源队名未同步，或该队尚未出场。"
                )
                return
            team_name = matched_team

        fallback = formatter.format_event_player_stats(
            result, limit, player_name, team_name=team_name, reverse=reverse
        )
        yield await self._image_or_text(
            event,
            render_event_stats_card,
            fallback,
            result,
            player_name=player_name,
            team_name=team_name,
            max_items=limit,
            reverse=reverse,
            log_name="赛事选手数据卡片",
        )

    @hltv.command("results", alias={"赛果", "结果"})
    async def results(self, event: AstrMessageEvent, days: int = 0):
        """近期赛果，可带天数"""
        days = days if days > 0 else self.default_days
        days = min(days, 7)
        if tip := self._waiting_tip(event, results_key(days, 0)):
            yield tip
        try:
            # 赛果不做星级过滤：已经打完的比赛用户要的是完整结果
            data = await self.client.get_results(days=days)
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        fallback = formatter.format_results(data, days, self.max_items)
        yield await self._image_or_text(
            event,
            render_results_card,
            fallback,
            self._limit_items(data),
            f"近 {days} 天赛果",
            log_name="赛果卡片",
        )

    @hltv.command("ranking", alias={"排名", "排行"})
    async def ranking(self, event: AstrMessageEvent, kind: str = ""):
        """排名：默认 VRS 前 30，可加地区、hltv 和条数"""
        raw = self._rest_after(event, {"ranking", "排名", "排行"}, kind)
        try:
            arg, limit = self._parse_ranking_query(raw)
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        if arg in ("hltv", "h"):
            use_vrs, region = False, None
            key, title = RANKING_HLTV_KEY, "HLTV 战队排名 Top50"
        elif arg in ("", "v", "vrs", "valve"):
            use_vrs, region = True, None
            key, title = vrs_key(None), "Valve VRS 排名（全球）"
        elif arg in VRS_REGIONS:
            use_vrs, region = True, VRS_REGIONS[arg]
            key = vrs_key(region)
            title = f"Valve VRS 排名（{_REGION_CN.get(region, region)}）"
        else:
            yield event.plain_result(
                "用法：/hltv ranking [条数] [地区|hltv]\n"
                "· 条数范围 1-50，默认 30；条数和地区顺序可以交换\n"
                "· 默认显示 Valve VRS 全球排名（V社积分）\n"
                "· 地区：asia/亚洲、europe/欧洲、americas/美洲\n"
                "· hltv：HLTV 自家世界排名\n"
                "· 示例：/hltv ranking 30 asia、/hltv ranking hltv 50"
            )
            return
        if tip := self._waiting_tip(event, key):
            yield tip
        try:
            if use_vrs:
                data = await self.client.get_vrs_ranking(region)
            else:
                data = await self.client.get_top_teams(50)
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        show_region = use_vrs and region is None
        fallback = formatter.format_ranking(data, limit, title, show_region=show_region)
        yield await self._image_or_text(
            event,
            render_ranking_card,
            fallback,
            data[:limit],
            title,
            show_region=show_region,
            max_items=limit,
            log_name="排名卡片",
        )

    @hltv.command("events", alias={"赛事"})
    async def events(self, event: AstrMessageEvent):
        """近期赛事"""
        if tip := self._waiting_tip(event, EVENTS_KEY):
            yield tip
        try:
            data = await self.client.get_events()
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        fallback = formatter.format_events(data, self.max_items)
        yield await self._image_or_text(
            event,
            render_events_card,
            fallback,
            self._limit_items(data),
            log_name="赛事卡片",
        )

    @hltv.command("top20", alias={"年度榜单"})
    async def top20(
        self, event: AstrMessageEvent, year: str = "", rank: str = ""
    ):
        """HLTV 年度 TOP20 榜单或指定名次新闻；默认上一年。"""
        latest = self.client.latest_top20_year()
        raw_year = str(year or "").strip()
        if raw_year:
            try:
                selected = int(raw_year)
            except ValueError:
                yield event.plain_result(
                    "用法：/hltv top20 [年份] [名次]，例如 /hltv top20 2025 18"
                )
                return
        else:
            selected = latest
        if selected < TOP20_MIN_YEAR or selected > latest:
            yield event.plain_result(
                f"TOP20 年份范围为 {TOP20_MIN_YEAR}-{latest}；不填年份默认查询 {latest}。"
            )
            return
        raw_rank = str(rank or "").strip()
        selected_rank = 0
        if raw_rank:
            try:
                selected_rank = int(raw_rank)
            except ValueError:
                yield event.plain_result("TOP20 名次必须是 1-20 的整数。")
                return
            if not 1 <= selected_rank <= 20:
                yield event.plain_result("TOP20 名次范围为 1-20。")
                return

        cache_key = (
            f"top20:player:{selected}:{selected_rank}"
            if selected_rank
            else f"top20:{selected}"
        )
        if tip := self._waiting_tip(event, cache_key):
            yield tip
        if selected_rank:
            try:
                result = await self.client.get_top20_player(
                    selected, selected_rank
                )
            except HltvError as e:
                yield event.plain_result(str(e))
                return

            original_title = str(result.get("title") or "")
            title = original_title
            description = str(result.get("description") or "")
            if self.translate_news:
                translated = await self._translate_to_chinese(
                    [title, description]
                )
                title, description = translated
            card_data = {
                **result,
                "title": title,
                "description": description,
            }
            image = result.get("image_path")
            if not image:
                try:
                    image = await asyncio.to_thread(
                        render_top20_player_card, card_data
                    )
                except Exception as e:
                    logger.warning(f"[hltv] TOP20 个人卡片渲染失败，回退文本: {e!r}")

            news_text = formatter.format_news_detail(
                title,
                [description] if description else [],
                str(result.get("url") or ""),
                original_title=original_title,
            )
            if image:
                chain = MessageChain().message(news_text).file_image(str(image))
                yield event.chain_result(chain.chain)
            else:
                yield event.plain_result(
                    news_text + "\n\nTOP20 个人图片生成失败，请通过新闻原文查看。"
                )
            return

        try:
            result = await self.client.get_top20(selected)
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        image = result.get("image_path")
        if image:
            yield event.image_result(str(image))
            return
        players = result.get("players") or []
        yield await self._image_or_text(
            event,
            render_top20_card,
            formatter.format_top20(players, selected),
            players,
            selected,
            log_name="TOP20 卡片",
        )

    @hltv.command("team", alias={"战队"})
    async def team(self, event: AstrMessageEvent, name: str = ""):
        """战队信息，任意战队"""
        name = self._rest_after(event, {"team", "战队"}, name)
        if not name:
            yield event.plain_result("用法：/hltv team <战队名称>，例如 /hltv team navi")
            return
        if tip := self._waiting_tip(event):
            yield tip
        try:
            data = await self.client.find_team(name)
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        yield await self._image_or_text(
            event,
            render_team_card,
            formatter.format_team(data),
            data,
            log_name="战队卡片",
        )

    @hltv.command("player", alias={"选手"})
    async def player(self, event: AstrMessageEvent, nickname: str = ""):
        """选手信息，任意选手"""
        nickname = self._rest_after(event, {"player", "选手"}, nickname)
        if not nickname:
            yield event.plain_result("用法：/hltv player <选手昵称或俗称>，例如 /hltv player 总监")
            return
        if tip := self._waiting_tip(event):
            yield tip
        try:
            data = await self.client.find_player(nickname)
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        try:
            await self.client.prepare_player_assets(data)
        except Exception as e:
            logger.warning(f"[hltv] 官方奖杯图片缓存失败，使用内置徽章: {e!r}")
        yield await self._image_or_text(
            event,
            render_player_card,
            formatter.format_player(data),
            data,
            log_name="选手卡片",
        )

    @hltv.command("news", alias={"新闻"})
    async def news(self, event: AstrMessageEvent, index: int = 0):
        """今日新闻，加序号看详情"""
        if tip := self._waiting_tip(event, NEWS_KEY if index <= 0 else None):
            yield tip
        try:
            items = await self.client.get_news()
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        if index > 0:
            if index > len(items):
                yield event.plain_result(
                    f"没有第 {index} 条新闻（今日共 {len(items)} 条）。"
                )
                return
            item = items[index - 1]
            try:
                detail = await self.client.get_news_detail(item["url"])
            except HltvError as e:
                yield event.plain_result(str(e))
                return
            original_title = detail.get("title") or item.get("title") or ""
            title = original_title
            paras = list(detail.get("paragraphs") or [])
            if not paras and item.get("desc"):
                paras = [str(item["desc"])]
            if self.translate_news:
                translated = await self._translate_to_chinese([title] + paras)
                title, paras = translated[0], translated[1:]
            yield event.plain_result(
                formatter.format_news_detail(
                    title, paras, item["url"], original_title=original_title
                )
            )
            return
        # 列表：只翻译将要展示的条目，且缓存过的不重复翻译
        shown = items[: self.max_items] if self.max_items > 0 else items
        if self.translate_news:
            pending = [
                it
                for it in shown
                if not self._is_chinese_translation(
                    str(it.get("title") or ""), str(it.get("title_zh") or "")
                )
            ]
            if pending:
                translated = await self._translate_to_chinese(
                    [str(it.get("title", "")) for it in pending]
                )
                for it, zh in zip(pending, translated):
                    source = str(it.get("title") or "")
                    if self._is_chinese_translation(source, zh):
                        it["title_zh"] = zh
                    else:
                        it.pop("title_zh", None)
        fallback = formatter.format_news(items, self.max_items)
        yield await self._image_or_text(
            event,
            render_news_card,
            fallback,
            shown,
            log_name="新闻卡片",
        )

    @hltv.command("antijutou", alias={"防剧透"})
    async def antijutou(self, event: AstrMessageEvent, minutes: str = ""):
        """调整当前正在进行的大赛 Rating 延迟。"""
        raw = self._rest_after(event, {"antijutou", "防剧透"}, minutes)
        delta = self._parse_spoiler_minutes(raw)
        if delta is None:
            yield event.plain_result(
                "用法：/hltv 防剧透 <数字>（antijutou 是同一命令）\n"
                "只填数字，默认单位为分钟；正数增加，负数减少，支持任意小数。"
            )
            return

        try:
            events = self._top_live_events(
                await self.client.get_live_matches(min_stars=1)
            )
        except HltvError as e:
            yield event.plain_result(str(e))
            return
        if not events:
            yield event.plain_result(
                "当前没有正在进行的大赛，防剧透设置未修改。"
            )
            return
        if len(events) > 1:
            listing = "\n".join(f"- {name}" for name in events)
            yield event.plain_result(
                "当前有多个并列最高星级的直播赛事，无法自动确定目标：\n"
                f"{listing}\n防剧透设置未修改。"
            )
            return

        event_name = events[0]
        store = getattr(self, "spoiler_delays", None)
        if store is None:
            store = SpoilerDelayStore()
            self.spoiler_delays = store
        extra = store.adjust_extra_minutes(event_name, delta)
        total = extra
        delta_text = self._format_minutes(delta)
        if delta > 0:
            delta_text = f"+{delta_text}"
        yield event.plain_result(
            f"已更新「{event_name}」防剧透设置。\n"
            f"本次调整：{delta_text} 分钟\n"
            f"当前 Rating 推送延迟：{self._format_minutes(total)} 分钟\n"
            "该设置全局生效，仅作用于本赛事。"
        )

    @staticmethod
    def _typo_hint(typo: str) -> str:
        close = difflib.get_close_matches(
            typo.lower(), _KNOWN_SUBCOMMANDS, n=1, cutoff=0.5
        )
        hint = (
            f"，你是想输入 /hltv {close[0]} 吗？"
            if close
            else "。发送 /hltv help 查看全部指令。"
        )
        return f"❓ 未知子指令「{typo}」{hint}"

    async def _dispatch(self, event: AstrMessageEvent, tokens: list[str]):
        """免 @ 模式的手动分发：token → 对应指令 handler。"""
        sub = tokens[1].lower() if len(tokens) > 1 else ""
        args = tokens[2:]

        def _int_arg(default: int = 0) -> int:
            try:
                return int(args[0])
            except (IndexError, ValueError):
                return default

        if not sub or sub in ("help", "帮助"):
            handler = self.help(event)
        elif sub in ("today", "今日", "今天", "今日赛程"):
            handler = self.today(event)
        elif sub in ("matches", "比赛", "大赛"):
            handler = self.matches(event, days=_int_arg())
        elif sub in ("live", "直播"):
            handler = self.live(event)  # 队名由 _rest_after 从原文提取
        elif sub in ("results", "赛果", "结果"):
            handler = self.results(event, days=_int_arg())
        elif sub in ("ranking", "排名", "排行"):
            handler = self.ranking(event, kind=args[0] if args else "")
        elif sub in ("top20", "年度榜单"):
            handler = self.top20(
                event,
                year=args[0] if args else "",
                rank=args[1] if len(args) > 1 else "",
            )
        elif sub in ("events", "赛事"):
            handler = self.events(event)
        elif sub in ("stats", "数据", "选手数据"):
            handler = self.stats(event)
        elif sub in ("team", "战队"):
            handler = self.team(event)
        elif sub in ("player", "选手"):
            handler = self.player(event)
        elif sub in ("rating", "评分"):
            handler = self.rating(event)
        elif sub in ("news", "新闻"):
            handler = self.news(event, index=_int_arg())
        elif sub in ("antijutou", "防剧透"):
            handler = self.antijutou(event, minutes=" ".join(args))
        elif sub in ("sub", "订阅"):
            handler = self.sub(event)
        elif sub in ("unsub", "退订", "取消订阅"):
            handler = self.unsub(event)
        else:
            yield event.plain_result(self._typo_hint(tokens[1]))
            return
        async for r in handler:
            yield r

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def catch_hltv_messages(self, event: AstrMessageEvent):
        """三件事：
        1. 将 /live 作为 /hltv live 的快捷入口；
        2. 免 @ 响应——群里没 @ 机器人、全局唤醒前缀也没命中时，
           以 /hltv 开头的消息由本插件自行分发（free_wake 配置可关）；
        3. 正常唤醒但子指令拼错时给纠错提示（框架对未知子指令静默）。
        合法指令走框架派发，这里会跳过，不会重复回复。"""
        tokens = (event.message_str or "").strip().split()
        if not tokens:
            return
        head = tokens[0].lower()
        woke = bool(getattr(event, "is_at_or_wake_command", False))
        if head == "/live" or (head == "live" and woke):
            if not self.free_wake and not woke:
                return
            async for r in self.live(event):
                yield r
            return
        if woke:
            # 已唤醒：唤醒前缀已被剥掉，首 token 是 "hltv"
            if head != "hltv" or len(tokens) < 2:
                return
            if tokens[1].lower() in _KNOWN_SUBCOMMANDS:
                return
            yield event.plain_result(self._typo_hint(tokens[1]))
            return
        # 未唤醒：只认 "/hltv" 开头，避免误伤普通聊天
        if not self.free_wake or head != "/hltv":
            return
        async for r in self._dispatch(event, tokens):
            yield r

    # ---------------------------------------------------------------- 订阅推送

    @hltv.command("sub", alias={"订阅"})
    async def sub(self, event: AstrMessageEvent):
        """在本会话订阅每日赛程推送"""
        umo = event.unified_msg_origin
        sessions = [s for s in (self.config.get("push_sessions") or []) if s]
        if umo in sessions:
            yield event.plain_result("本会话已订阅每日赛程推送。")
            return
        sessions.append(umo)
        self.config["push_sessions"] = sessions
        self.config.save_config()
        extra = "" if self.enable_push else "\n⚠️ 推送总开关未开启，请在 WebUI 插件配置中打开 enable_push。"
        yield event.plain_result(f"✅ 已订阅，每天 {self.push_time} 推送今日赛程。{extra}")

    @hltv.command("unsub", alias={"退订", "取消订阅"})
    async def unsub(self, event: AstrMessageEvent):
        """退订本会话的每日赛程推送"""
        umo = event.unified_msg_origin
        sessions = [s for s in (self.config.get("push_sessions") or []) if s]
        if umo not in sessions:
            yield event.plain_result("本会话没有订阅每日赛程推送。")
            return
        sessions.remove(umo)
        self.config["push_sessions"] = sessions
        self.config.save_config()
        yield event.plain_result("已退订每日赛程推送。")

    async def initialize(self):
        """AstrBot 在每次加载/重载插件时都会调用 initialize；
        on_astrbot_loaded 钩子只在进程启动时触发一次，WebUI 保存配置
        走的是 reload 路径，用它启动推送会在重载后永远失效。"""
        if self.enable_push and self._push_task is None:
            self._push_task = asyncio.create_task(self._push_loop())
            logger.info(f"[hltv] 每日推送已启动（{self.push_time}）")
        self._ensure_live_watch_task()

    def _seconds_until_push(self) -> float:
        h, m = self._push_hm
        now = self.client._now_local()
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return max((target - now).total_seconds(), 1.0)

    async def _push_loop(self):
        while True:
            try:
                await asyncio.sleep(self._seconds_until_push())
                await self._do_push()
                # 跨过当前分钟，避免同一分钟内重复触发
                await asyncio.sleep(61)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[hltv] 推送循环异常: {e!r}")
                await asyncio.sleep(300)

    async def _do_push(self):
        sessions = [s for s in (self.config.get("push_sessions") or []) if s]
        if not sessions:
            return
        try:
            data, note = await self._fetch_today_view()
        except HltvError as e:
            logger.warning(f"[hltv] 每日推送查询失败，本次跳过: {e}")
            return
        text = "⏰ HLTV 每日赛程\n" + formatter.format_today(
            data, self.max_items, self.min_stars, bool(self.event_keywords), note
        )
        for umo in sessions:
            try:
                delivered = await self.context.send_message(
                    umo, MessageChain().message(text)
                )
                if delivered is False:
                    logger.warning(f"[hltv] 未找到每日推送目标平台: {umo}")
            except Exception as e:
                logger.warning(f"[hltv] 推送到 {umo} 失败: {e!r}")

    async def _live_watch_loop(self):
        while True:
            try:
                await self._poll_live_subscriptions()
                await asyncio.sleep(self.live_poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[hltv] 直播提醒循环异常: {e!r}")
                await asyncio.sleep(self.live_poll_interval)

    async def _poll_live_subscriptions(self) -> None:
        subscriptions = self.live_subscriptions.all()
        now = int(time())
        active = []
        for item in subscriptions:
            created_at = int(item.get("created_at") or now)
            expires_at = created_at + 12 * 60 * 60
            if item.get("pending_start") and int(item.get("start_unix") or 0):
                expires_at = int(item["start_unix"]) + 12 * 60 * 60
            if now >= expires_at:
                self.live_subscriptions.remove(item)
            else:
                active.append(item)
        matches: dict[str, str] = {}
        for item in active:
            start_unix = int(item.get("start_unix") or 0)
            if item.get("pending_start") and start_unix > now + 10 * 60:
                continue
            matches.setdefault(str(item.get("match_id") or ""), str(item.get("url") or ""))

        for match_id, url in matches.items():
            try:
                background_request = getattr(self.client, "background_request", None)
                if callable(background_request):
                    async with background_request():
                        snapshot = await self.client.get_match_snapshot(
                            match_id, url, watch=True
                        )
                else:
                    snapshot = await self.client.get_match_snapshot(
                        match_id, url, watch=True
                    )
            except HltvCooldown:
                # The request layer logs once when entering each cooldown.
                continue
            except HltvError as e:
                logger.warning(f"[hltv] 直播提醒查询失败({match_id}): {e}")
                continue
            await self._dispatch_live_notices(match_id, snapshot, now)
            map_total = int(snapshot.get("map_total") or len(snapshot.get("maps") or []))
            waiting = [
                int(item.get("last_map_index") or 0)
                for item in self.live_subscriptions.all()
                if str(item.get("match_id") or "") == match_id
                and (
                    item.get("pending_start") or item.get("awaiting_map_start")
                    or 0 < int(item.get("last_map_index") or 0) < map_total
                )
            ]
            task = self._opening_tasks.get(match_id)
            if waiting and snapshot.get("_opening_config") and snapshot.get("status") == "live":
                if task is None or task.done():
                    self._opening_tasks[match_id] = asyncio.create_task(
                        self._watch_map_opening(match_id, snapshot, min(waiting))
                    )
            elif task is not None:
                task.cancel()
        for match_id, task in list(self._opening_tasks.items()):
            if match_id not in matches:
                task.cancel()
            if task.done():
                self._opening_tasks.pop(match_id)

    async def _watch_map_opening(self, match_id: str, snapshot: dict, after_map: int):
        try:
            opening = await self.client.wait_for_map_opening(snapshot, after_map)
            if opening:
                logger.info(
                    f"[hltv] 开图信号({match_id}) MAP {opening['active_map_index']} "
                    f"{opening['current_map_name']} {opening['current_score']} "
                    f"source={opening.get('score_source', '')}"
                )
                await self._dispatch_live_notices(match_id, opening, int(time()))
                return
        except Exception as e:
            logger.warning(f"[hltv] 开图监听失败({match_id}): {type(e).__name__}")
        # Fall back to regular polling before attempting another connection.
        await asyncio.sleep(max(self.live_poll_interval, 90))

    async def _dispatch_live_notices(self, match_id: str, snapshot: dict, now: int):
        async with self._live_notice_lock:
            for item in self.live_subscriptions.all():
                if (
                    str(item.get("match_id") or "") != match_id
                    or not self.live_subscriptions.contains(item)
                ):
                    continue
                updated, events, finished = advance_subscription(
                    item,
                    snapshot,
                    now=now,
                    rating_delay_seconds=self._rating_delay_seconds(
                        snapshot.get("event") or item.get("event")
                    ),
                )
                if not events:
                    self.live_subscriptions.update(updated)
                    continue
                sent = True
                for notice in events:
                    kind = notice.get("kind")
                    if kind == "match_finished":
                        text = formatter.format_match_finished(snapshot)
                    elif kind == "map_finished":
                        text = formatter.format_map_rating(
                            snapshot, notice.get("map") or {}
                        )
                    else:
                        text = formatter.format_map_started(snapshot)
                    try:
                        chain = MessageChain().at(
                            str(item.get("user_name") or item.get("user_id") or ""),
                            str(item.get("user_id") or ""),
                        )
                        if kind in {"map_finished", "match_finished"}:
                            try:
                                card = await asyncio.to_thread(
                                    render_rating_card,
                                    snapshot,
                                    map_rating=(
                                        notice.get("map")
                                        if kind == "map_finished"
                                        else None
                                    ),
                                )
                                chain.message("\n").file_image(str(card))
                            except Exception as e:
                                logger.warning(
                                    f"[hltv] Rating 图片渲染失败，回退文本: {e!r}"
                                )
                                chain.message("\n" + text)
                        else:
                            chain.message("\n" + text)
                        delivered = await self.context.send_message(
                            str(item.get("umo") or ""), chain
                        )
                        if delivered is False:
                            sent = False
                            logger.warning(
                                f"[hltv] 未找到直播提醒目标平台({match_id}, "
                                f"{item.get('umo')})，保留订阅等待重试"
                            )
                            break
                    except Exception as e:
                        sent = False
                        logger.warning(
                            f"[hltv] 直播提醒发送失败({match_id}, {item.get('umo')}): {e!r}"
                        )
                        break
                if sent:
                    if finished:
                        self.live_subscriptions.remove(item)
                    else:
                        self.live_subscriptions.update(updated)

    # ---------------------------------------------------------------- 生命周期

    async def terminate(self):
        """插件卸载/停用时清理。"""
        tasks = [
            task for task in (self._push_task, self._live_watch_task, *self._opening_tasks.values())
            if task
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._push_task = None
        self._live_watch_task = None
        self._opening_tasks.clear()
        await self.client.close()
        self.client.clear_cache()
        logger.info("[hltv] 插件已卸载")
