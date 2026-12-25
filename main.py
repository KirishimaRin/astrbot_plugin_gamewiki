"""AstrBot entry points for commands and model-facing evidence tools."""

import asyncio
import json
import re
import tempfile
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .wiki.cache import Cache
from .wiki.assistant import CommandAssistant
from .wiki.card import clear_font_cache, font_description, render_card
from .wiki.client import WikiClient
from .wiki.conversation import NUMBER, Conversations, is_followup, looks_like_followup
from .wiki.games import PROFILES, GameProfile, normalize_slang, parse_alias_config
from .wiki.images import prepared_image
from .wiki.limits import Limiter
from .wiki.models import WikiError
from .wiki.query import QueryService
from .wiki.sources import ArknightsSources, EndfieldSources, WuwaSources
from .wiki.akedata import AkeClient, AkeService
from .wiki.kurobbs import KuroBbsClient, KuroBbsService
from .wiki.spirecodex import SpireCodexClient, SpireCodexService
from .wiki.chineseguides import ChineseGuideService

ADMIN_WORDS = {"stats", "clear-cache", "session", "doctor"}
# Aligns with the conversation topic lifetime: followups inside one topic
# never resend the same picture, a fresh topic later may.
IMAGE_DEDUP_TTL = 600


class GameWiki(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)

        def number(key, default, low, high):
            try:
                value = float(config.get(key, default))
                return max(low, min(high, value))
            except (TypeError, ValueError):
                return default

        global_aliases, game_aliases = parse_alias_config(
            config.get("aliases", []), config.get("game_aliases")
        )
        self.sessions = {
            s.strip()
            for s in config.get("enabled_sessions", [])
            if isinstance(s, str) and s.strip()
        }
        self.debug_log = bool(config.get("debug_log", False))
        self.image_reply = bool(config.get("image_reply", True))
        self.conversation_enabled = bool(config.get("conversation_enabled", True))
        # 查询开始先回一条提示，避免长时间静默让用户以为没响应。
        self.query_notice = bool(config.get("query_notice", True))
        self.conversations = Conversations()
        self.recent_outcomes: dict[str, str] = {}
        self.recent_sources: dict[str, str] = {}
        self.brief_chars = int(number("reply_brief_chars", 350, 200, 1500))
        self.detailed_chars = int(number("reply_question_chars", 750, 300, 2000))
        self.model_timeout = number("model_timeout_seconds", 20, 2, 60)
        # 空串=跟随会话当前模型；否则固定使用该服务提供商。
        self.model_provider = str(config.get("model_provider", "") or "").strip()
        # 杀戮尖塔2 可切换到自建 Spire Codex 实例；空串使用官方地址。
        self.spire_codex_base = str(config.get("spire_codex_base", "") or "").strip()
        self.spire_codex_cdn = str(config.get("spire_codex_cdn", "") or "").strip()
        self.kuro_bbs_base = str(config.get("kuro_bbs_base", "") or "").strip()
        self.sts2_chinese_sources = bool(config.get("sts2_chinese_sources", True))
        self.sts2_chinese_timeout = number("sts2_chinese_timeout_seconds", 20, 5, 60)
        self.model_fallback_hits = 0
        self.overview_chars = int(number("overview_chars", 250, 150, 500))
        data_root = Path(get_astrbot_data_path()) / "plugin_data"
        directory = data_root / "astrbot_plugin_gamewiki"
        if not directory.exists():
            # Preserve caches, session switches and font overrides on upgrades.
            for old_name in ("gamewiki", "genshinimpactsearch"):
                legacy = data_root / old_name
                if legacy.is_dir():
                    directory = legacy
                    break
        self.data_dir = directory
        clear_font_cache()
        configured_games = config.get("games", list(PROFILES))
        if not isinstance(configured_games, list):
            configured_games = list(PROFILES)
        games = list(
            dict.fromkeys(
                g for g in configured_games if isinstance(g, str) and g in PROFILES
            )
        ) or list(PROFILES)
        # Every client shares one Cache: they write one sqlite file, and
        # clear-cache must count and drop each entry exactly once.
        cache = Cache(directory)
        self.cache = cache
        self.services: dict[
            str,
            QueryService
            | ArknightsSources
            | EndfieldSources
            | SpireCodexService
            | WuwaSources,
        ] = {}
        self.clients: list[WikiClient | ChineseGuideService] = []
        self._image_slots = asyncio.Semaphore(2)
        # Sent portraits within one chat, kept until the conversation topic
        # would have expired; restarts reset it.
        self._recent_images: dict[tuple[str, str], float] = {}

        def build_service(code, source):
            profile = PROFILES[code]
            client = WikiClient(
                cache,
                number("timeout_seconds", 8, 2, 15),
                concurrency=int(number("upstream_concurrency", 2, 1, 8)),
                pace=number("upstream_pace_seconds", 0.3, 0.1, 2),
                game=code,
                source=source,
            )
            self.clients.append(client)
            return QueryService(
                client,
                profile=profile,
                aliases={**global_aliases, **game_aliases.get(code, {})},
                timeout=number("query_timeout_seconds", 15, 5, 30),
                search_ttl=number("search_cache_seconds", 600, 0, 3600),
                page_ttl=number("page_cache_seconds", 21600, 0, 86400),
                max_chars=int(number("max_evidence_chars", 6000, 1000, 8000)),
            )

        for code in games:
            if code == "arknights":
                self.services[code] = ArknightsSources(
                    build_service(code, "prts"),
                    build_service(code, "bwiki"),
                    timeout=number("query_timeout_seconds", 15, 5, 30),
                )
            elif code == "zmd":
                client = AkeClient(
                    cache,
                    number("timeout_seconds", 8, 2, 15),
                    concurrency=int(number("upstream_concurrency", 2, 1, 8)),
                    pace=number("upstream_pace_seconds", 0.3, 0.1, 2),
                )
                self.clients.append(client)
                primary = AkeService(
                    client,
                    aliases={**global_aliases, **game_aliases.get(code, {})},
                    timeout=number("query_timeout_seconds", 15, 5, 30),
                    search_ttl=number("search_cache_seconds", 600, 0, 3600),
                    page_ttl=number("page_cache_seconds", 21600, 0, 86400),
                    max_chars=int(number("max_evidence_chars", 6000, 1000, 8000)),
                )
                self.services[code] = EndfieldSources(
                    primary,
                    build_service(code, "bwiki"),
                    timeout=number("query_timeout_seconds", 15, 5, 30),
                )
            elif code == "sts2":
                client = SpireCodexClient(
                    cache,
                    number("timeout_seconds", 8, 2, 15),
                    concurrency=int(number("upstream_concurrency", 2, 1, 8)),
                    pace=number("upstream_pace_seconds", 0.3, 0.1, 2),
                    base=self.spire_codex_base,
                )
                self.clients.append(client)
                chinese = None
                if self.sts2_chinese_sources:
                    chinese = ChineseGuideService(
                        cache,
                        timeout=self.sts2_chinese_timeout,
                    )
                    self.clients.append(chinese)
                self.services[code] = SpireCodexService(
                    client,
                    aliases={**global_aliases, **game_aliases.get(code, {})},
                    timeout=number("query_timeout_seconds", 15, 5, 30),
                    search_ttl=number("search_cache_seconds", 600, 0, 3600),
                    # EA 期数据变动快，sts2 详情默认 1 小时而非全局 6 小时。
                    page_ttl=number("sts2_page_cache_seconds", 3600, 600, 86400),
                    max_chars=int(number("max_evidence_chars", 6000, 1000, 8000)),
                    base=self.spire_codex_base,
                    cdn=self.spire_codex_cdn,
                    chinese=chinese,
                )
            elif code == "ww":
                client = KuroBbsClient(
                    cache,
                    number("timeout_seconds", 8, 2, 15),
                    concurrency=int(number("upstream_concurrency", 2, 1, 8)),
                    pace=number("upstream_pace_seconds", 0.3, 0.1, 2),
                    base=self.kuro_bbs_base,
                )
                self.clients.append(client)
                primary = KuroBbsService(
                    client,
                    aliases={**global_aliases, **game_aliases.get(code, {})},
                    timeout=number("query_timeout_seconds", 15, 5, 30),
                    search_ttl=number("search_cache_seconds", 600, 0, 3600),
                    page_ttl=number("page_cache_seconds", 21600, 0, 86400),
                    max_chars=int(number("max_evidence_chars", 6000, 1000, 8000)),
                )
                self.services[code] = WuwaSources(
                    primary,
                    build_service(code, "bwiki"),
                    timeout=number("query_timeout_seconds", 15, 5, 30),
                )
            else:
                self.services[code] = build_service(code, "bwiki")
        self.limiter = Limiter(
            cooldown=number("user_cooldown_seconds", 5, 0, 60),
            per_user=int(number("user_rate_limit", 6, 0, 60)),
            per_minute=int(number("global_rate_limit", 30, 0, 300)),
        )
        self.session_overrides = self._load_session_overrides(directory)
        self._command_aliases = config.get("command_aliases")
        self._bound_commands = {}

    async def initialize(self):
        """Attach aliases to the original handlers, retaining AstrBot's wake and permission checks."""
        self._unbind_commands()
        if not isinstance(self._command_aliases, dict) or not any(
            self._command_aliases.values()
        ):
            return
        from astrbot.core.star.star_handler import star_handlers_registry

        commands = {}
        taken = set()
        for handler in star_handlers_registry:
            for item in handler.event_filters:
                if not hasattr(item, "get_complete_command_names"):
                    continue
                taken.update(
                    name.casefold() for name in item.get_complete_command_names()
                )
                if handler.handler_module_path == __name__:
                    commands[handler.handler_name] = item

        for code in PROFILES:
            raw = self._command_aliases.get(code)
            if code not in self.services or not isinstance(raw, str) or not raw.strip():
                continue
            command = commands.get(f"wiki_command_{code}")
            if command is None:
                logger.warning("未找到 %s 的游戏指令，跳过别名配置", code)
                continue
            added = set()
            for token in re.split(r"[\s,，、;；]+", raw):
                name = token.lstrip("/／")
                if not name or name in added:
                    continue
                if not re.fullmatch(r"[\w-]{1,32}", name) or name.isdecimal():
                    logger.warning("忽略无效游戏指令别名：%r", name)
                    continue
                if name.casefold() in taken:
                    logger.warning("游戏指令别名 /%s 已被占用，跳过 %s", name, code)
                    continue
                taken.add(name.casefold())
                added.add(name)
            if added:
                command.alias.update(added)
                # AstrBot caches complete command names after the first lookup.
                command._cmpl_cmd_names = None
                self._bound_commands[code] = (command, added)

    def _unbind_commands(self):
        for command, added in self._bound_commands.values():
            command.alias.difference_update(added)
            command._cmpl_cmd_names = None
        self._bound_commands.clear()

    def _load_session_overrides(self, directory: Path) -> dict:
        path = directory / "session-overrides.json"
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(values, dict):
                return {}
            return {k: v for k, v in values.items() if isinstance(v, bool)}
        except (OSError, ValueError):
            return {}

    def _save_session_overrides(self, directory: Path) -> bool:
        path = directory / "session-overrides.json"
        temporary = path.with_suffix(".json.tmp")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(self.session_overrides, ensure_ascii=False), encoding="utf-8"
            )
            temporary.replace(path)
        except OSError:
            logger.warning("会话开关持久化失败", exc_info=True)
            return False
        return True

    async def terminate(self):
        self._unbind_commands()
        for client in self.clients:
            await client.close()

    def _allowed(self, event: AstrMessageEvent) -> bool:
        origin = event.unified_msg_origin
        override = self.session_overrides.get(origin)
        if override is not None:
            # An in-group admin switch takes precedence over the whitelist.
            return override
        return not self.sessions or origin in self.sessions

    def _limited(self, event: AstrMessageEvent, cooldown: bool = True) -> None:
        # Administrators are exempt so they can always debug a busy bot.
        if not event.is_admin():
            user = event.get_sender_id() or event.unified_msg_origin
            self.limiter.check(user, cooldown=cooldown)

    def _debug(self, result: dict) -> None:
        if self.debug_log and isinstance(result, dict) and result.get("selection"):
            logger.info(
                f"百科 selection: {json.dumps(result['selection'], ensure_ascii=False)}"
            )

    async def _run(self, action, *args):
        try:
            result = await action(*args)
            self._debug(result)
            return result
        except WikiError as exc:
            return {"status": "error", "code": exc.code, "message": str(exc)}
        except asyncio.TimeoutError:
            return {
                "status": "error",
                "code": "timeout",
                "message": "百科查询超时，请稍后重试。",
            }
        except Exception:
            logger.exception("百科查询发生异常")
            return {
                "status": "error",
                "code": "internal",
                "message": "百科查询异常，请查看插件日志。",
            }

    def _stats_text(self) -> str:
        lines = ["百科运行统计"]
        for code, service in self.services.items():
            data = service.stats()
            errors = data.pop("errors", {})
            lines.append(
                f"[{data.get('game', code)}] 上游 {data.get('upstream_requests', 0)} 次，"
                f"HTTP 缓存命中 {data.get('cache_hits', 0)}，合并 {data.get('coalesced', 0)}，"
                f"解析 {data.get('pages_parsed', 0)}（复用 {data.get('parse_cache_hits', 0)}）"
            )
            if errors:
                lines.append(
                    "  错误：" + "、".join(f"{k} {v}" for k, v in errors.items())
                )
        data = self.limiter.stats()
        lines.append(
            f"限流窗口：{data['window_calls']} 次 / 活跃用户 {data['tracked_users']}"
        )
        return "\n".join(lines)

    def _session_status(self, event: AstrMessageEvent) -> str:
        state = self.session_overrides.get(event.unified_msg_origin)
        source = (
            "手工开关"
            if state is not None
            else "配置白名单"
            if self.sessions
            else "默认配置"
        )
        mode = "" if state is not None else "（跟随配置）"
        return f"本会话百科查询：{'开启' if self._allowed(event) else '关闭'}{mode}；来源：{source}"

    async def _doctor_text(self, event: AstrMessageEvent) -> str:
        health = await self.cache.health()
        font = await asyncio.to_thread(font_description, self.data_dir / "fonts")
        lines = [
            "百科诊断（本地检查，不请求 Wiki，不调用模型生成）",
            f"启用游戏：{', '.join(self.services)}",
            self._session_status(event),
            f"数据目录：{self.data_dir}",
            f"字体目录：{self.data_dir / 'fonts'}",
            f"卡片字体：{font}",
            f"缓存读取：{'正常' if health['readable'] else '失败'}；"
            f"目录写入：{'正常' if health['writable'] else '失败'}",
            f"有效缓存：{health['entries']} 条 / {health['bytes']} 字节",
        ]
        lines.append(
            f"插件模型：固定使用 {self.model_provider}（不可用时回退会话模型）"
            if self.model_provider
            else "插件模型：跟随会话当前模型"
        )
        if self.model_fallback_hits:
            lines.append(f"模型回退：已回退会话模型 {self.model_fallback_hits} 次")
        try:
            provider = await asyncio.wait_for(
                self.context.get_current_chat_provider_id(umo=event.unified_msg_origin),
                timeout=self.model_timeout,
            )
            lines.append(
                f"会话模型配置：{'已选择（未验证实际调用）' if provider else '未选择'}"
            )
        except Exception:
            lines.append("会话模型配置：读取失败，命令可降级为原文摘录")
        for client in self.clients:
            info = client.health()
            lines.append(
                f"[{client.game}/{client.source}] 上游共享退避剩余 {info['blocked_seconds']} 秒；"
                f"进行中请求 {info['pending']}；客户端{'已关闭' if info['closed'] else '可用'}"
            )
            errors = client.stats().get("errors", {})
            if errors:
                lines.append(
                    "  累计错误：" + "、".join(f"{k} {v}" for k, v in errors.items())
                )
        reasons = {
            "intent_timeout": "问题解析模型超时",
            "intent_failed": "问题解析模型不可用或输出无效",
            "overview_timeout": "概览模型超时",
            "overview_rejected": "概览未通过长度或数字校验",
            "overview_failed": "概览模型不可用",
        }
        for game, outcome in self.recent_outcomes.items():
            lines.append(f"[{game}] 最近命令状态：{reasons.get(outcome, outcome)}")
            if self.recent_sources.get(game):
                lines.append(f"  最近来源：{self.recent_sources[game]}")
        if "arknights" in self.services:
            lines.append(
                "明日方舟搜索：PRTS 优先；不可用或无结果时回退 BWIKI，补读固定原来源"
            )
        if "zmd" in self.services:
            lines.append(
                "终末地搜索：AKEData 优先；异常、无结果或缺少所问内容时回退 BWIKI，补读固定原来源"
            )
        if not self.recent_outcomes:
            lines.append("最近命令状态：暂无记录")
        return "\n".join(lines)

    async def _admin_action(self, event: AstrMessageEvent, word: str):
        if not event.is_admin():
            yield event.plain_result("该操作仅限 AstrBot 管理员使用。")
            return
        if word == "stats":
            await event.send(event.plain_result(self._stats_text()))
            return
        if word == "doctor":
            await event.send(event.plain_result(await self._doctor_text(event)))
            return
        if word == "session":
            tail = event.message_str.split(maxsplit=2)
            arg = tail[2].strip().lower() if len(tail) > 2 else "status"
            origin = event.unified_msg_origin
            if arg == "status":
                await event.send(event.plain_result(self._session_status(event)))
                return
            if arg not in {"on", "off", "reset"}:
                await event.send(
                    event.plain_result("用法：/wikiop session on|off|status|reset")
                )
                return
            if arg == "reset":
                self.session_overrides.pop(origin, None)
            else:
                self.session_overrides[origin] = arg == "on"
            saved = self._save_session_overrides(self.data_dir)
            notice = "" if saved else "保存失败，仅本次运行生效，重启后可能恢复原状态。"
            await event.send(
                event.plain_result(self._session_status(event) + f"。{notice}")
            )
            return
        cleared = await self.cache.clear()
        parse_total = sum([await s.clear_parse_cache() for s in self.services.values()])
        yield event.plain_result(
            f"已清理缓存：HTTP 条目 {cleared} 条；已解析页面 {parse_total} 个。"
        )

    async def _wiki_command(
        self, event: AstrMessageEvent, profile: GameProfile, *, command_text=None
    ):
        """Shared handler: one wiki command per game profile."""
        # Parse the whole tail ourselves so multi-word questions are preserved.
        message = (event.message_str if command_text is None else command_text).strip()
        parts = message.split(maxsplit=1)
        word = parts[1].strip() if len(parts) > 1 else ""
        if not self._allowed(event):
            yield event.plain_result(
                "当前会话未启用百科查询，请在插件配置中添加本会话。"
            )
            return
        admin_word = word.split(maxsplit=1)[0] if word else ""
        if admin_word in ADMIN_WORDS:
            await event.send(event.plain_result("管理指令请使用：/wikiop " + word))
            return
        if len(parts) < 2 or parts[1].strip() == "help":
            await event.send(event.plain_result("查看统一帮助：/wikihelp"))
            return
        service = self.services.get(profile.code)
        if service is None:
            yield event.plain_result(
                f"{profile.name}百科未启用，请在插件配置 games 中加入 {profile.code}。"
            )
            return
        sender = event.get_sender_id()
        key = (event.unified_msg_origin, sender) if sender else None
        state = (
            self.conversations.get(key) if self.conversation_enabled and key else None
        )
        page_id, question, notice, source = None, "", "", ""
        selection = self.conversation_enabled and bool(NUMBER.fullmatch(word))
        followup = is_followup(word, state)
        if selection:
            if state is None or not state.candidates:
                yield event.plain_result("没有待选候选或候选已过期，请重新查询名称。")
                return
            if state.game != profile.code:
                yield event.plain_result(
                    f"当前候选属于{PROFILES[state.game].name}，请使用 /{PROFILES[state.game].command} 编号，"
                    "或输入当前游戏的完整条目名。"
                )
                return
            index = int(word) - 1
            if not 0 <= index < len(state.candidates):
                yield event.plain_result(f"请选择 1–{len(state.candidates)} 的编号。")
                return
            chosen = state.candidates[index]
            page_id, question = chosen["page_id"], state.question
            source = state.source
            word = chosen["title"]
            notice = f"已选择【{word}】（{profile.name}）\n\n"
        elif followup:
            if state.game != profile.code:
                self.conversations.forget(key)
                yield event.plain_result(
                    f"上一条目属于{PROFILES[state.game].name}；已切换到{profile.name}，请先输入完整条目名。"
                )
                return
            page_id, question = state.page_id, word
            source = state.source
            notice = f"继续查询【{state.title}】（{profile.name}）\n\n"
        elif self.conversation_enabled and looks_like_followup(word):
            yield event.plain_result(
                "没有可追问的条目或上下文已过期，请先输入完整条目名。"
            )
            return
        try:
            self._limited(event)
        except WikiError as exc:
            yield event.plain_result(str(exc))
            return
        # 过了限流说明这是一次真实查询；先把“正在查询”发出去，再进入
        # 搜索、读页和模型调用，长查询期间用户不会面对静默。
        if self.query_notice:
            try:
                await event.send(
                    event.plain_result(f"正在查询{profile.name}百科，请稍候…")
                )
            except Exception:
                # 提示发送失败不应中断真正的查询。
                logger.debug("查询提示发送失败，忽略", exc_info=True)
        ticket = (
            self.conversations.begin(key, preserve=selection or followup)
            if self.conversation_enabled and key
            else None
        )

        def on_result(result):
            self._debug(result)
            if self.conversation_enabled and key and ticket:
                result["command"] = profile.command
                self.conversations.remember(key, ticket, profile.code, result)

        session_provider = None

        async def session_model():
            nonlocal session_provider
            if session_provider is None:
                session_provider = await self.context.get_current_chat_provider_id(
                    umo=event.unified_msg_origin
                )
            return session_provider

        async def generate(prompt):
            # 配置了模型就固定用它；留空跟随会话当前模型。配置的模型
            # 不可用时回退会话模型一次，仍失败则由调用方降级原文摘录。
            provider_id = self.model_provider or await session_model()
            if not provider_id:
                raise RuntimeError("当前会话未配置聊天模型")
            try:
                response = await self.context.llm_generate(
                    chat_provider_id=provider_id, prompt=prompt
                )
            except Exception:
                fallback = await session_model()
                if not self.model_provider or not fallback or fallback == provider_id:
                    raise
                self.model_fallback_hits += 1
                if self.debug_log:
                    logger.warning(
                        "配置的模型 %s 调用失败，回退会话模型 %s",
                        provider_id,
                        fallback,
                    )
                response = await self.context.llm_generate(
                    chat_provider_id=fallback, prompt=prompt
                )
            return response.completion_text

        assistant = CommandAssistant(
            generate,
            model_timeout=self.model_timeout,
            summary_chars=self.overview_chars,
            brief=self.brief_chars,
            detailed=self.detailed_chars,
        )
        metrics = {}
        self.recent_sources.pop(profile.code, None)
        try:
            text, metrics = await assistant.answer(
                word,
                profile,
                service,
                page_id=page_id,
                question=question,
                source=source,
                on_result=on_result,
                card_enabled=self.image_reply,
            )
            self.recent_outcomes[profile.code] = metrics.get(
                "fallback_reason", metrics.get("outcome", "unknown")
            )
            self.recent_sources[profile.code] = metrics.get("source_key", "")
            if self.debug_log:
                logger.info(f"百科 command: {json.dumps(metrics, ensure_ascii=False)}")
        except WikiError as exc:
            text = str(exc)
            self.recent_outcomes[profile.code] = exc.code
        except asyncio.TimeoutError:
            text = "百科查询超时，请稍后重试。"
            self.recent_outcomes[profile.code] = "timeout"
        except Exception:
            logger.exception("百科命令查询发生异常")
            text = "百科查询异常，请查看插件日志。"
            self.recent_outcomes[profile.code] = "internal"
        # Deliver the answer before downloading a cold, potentially large portrait.
        # Send the formatted reply intact; the result pipeline may strip whitespace.
        await event.send(event.plain_result(notice + text))
        image_url = metrics.get("image_url") if isinstance(metrics, dict) else ""
        if self.image_reply and image_url:
            await self._send_entry_image(
                event, image_url, convert_webp=profile.code == "sts2"
            )
        card = metrics.get("card") if isinstance(metrics, dict) else None
        # The excerpt fallback already quotes the evidence verbatim; a card of
        # the same text would be a pure duplicate.
        if self.image_reply and card and not metrics.get("fallback"):
            if not await self._send_card(event, card, profile.accent):
                await event.send(event.plain_result(metrics["card_text"]))

    async def _send_card(self, event: AstrMessageEvent, card: dict, accent: tuple = ()):
        # Report delivery so the caller can send text when the card is unavailable.
        try:
            async with self._image_slots:
                png = await asyncio.to_thread(
                    render_card,
                    card["title"],
                    card["source"],
                    card["sections"],
                    accent,
                    font_dir=self.data_dir / "fonts",
                )
                if not png:
                    return False
                with tempfile.TemporaryDirectory(prefix="gamewiki-card-") as directory:
                    path = Path(directory) / "card.png"
                    path.write_bytes(png)
                    await event.send(event.image_result(str(path)))
                return True
        except Exception:
            logger.debug("证据卡片发送失败，忽略", exc_info=True)
            return False

    async def _send_entry_image(
        self, event: AstrMessageEvent, image_url: str, *, convert_webp=False
    ):
        key = (event.unified_msg_origin, image_url)
        now = time.monotonic()
        last = self._recent_images.get(key)
        if last is not None and now - last < IMAGE_DEDUP_TTL:
            return
        try:
            async with self._image_slots:
                options = {"convert_webp": True} if convert_webp else {}
                origins = tuple(
                    o for o in (self.spire_codex_base, self.kuro_bbs_base) if o
                )
                if origins:
                    options["origins"] = origins
                async with prepared_image(image_url, self.cache, **options) as image:
                    await event.send(event.image_result(image))
        except Exception:
            logger.debug("条目图片发送失败，忽略", exc_info=True)
            return
        self._recent_images[key] = now
        if len(self._recent_images) > 256:
            cutoff = now - IMAGE_DEDUP_TTL
            for stale, sent in list(self._recent_images.items()):
                if sent <= cutoff:
                    del self._recent_images[stale]
            while len(self._recent_images) > 256:
                self._recent_images.pop(next(iter(self._recent_images)))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def wiki_followup(self, event: AstrMessageEvent):
        """Continue only an active user's numbered choice or short section question."""
        if not self.conversation_enabled or not self._allowed(event):
            return
        sender = event.get_sender_id()
        if not sender:
            return
        key = (event.unified_msg_origin, sender)
        state = self.conversations.get(key)
        text = event.message_str.strip()
        if state and text and getattr(event, "is_at_or_wake_command", False):
            # A configured command like /技能 must not also trigger a plain follow-up.
            head = text.split(maxsplit=1)[0]
            if any(head in cmd.alias for cmd, _ in self._bound_commands.values()):
                return
        if state is None or not (
            (state.candidates and NUMBER.fullmatch(text)) or is_followup(text, state)
        ):
            return
        # Reuse the same command path for permissions, limits, and rendering.
        event.stop_event()
        async for reply in self._wiki_command(
            event,
            PROFILES[state.game],
            command_text=f"{PROFILES[state.game].command} {text}",
        ):
            await event.send(reply)

    @filter.command("ys")
    async def wiki_command_ys(self, event: AstrMessageEvent):
        """ys 名称或问题：查询原神 BWIKI，返回概览和来源。

        管理入口：/wikiop；统一帮助：/wikihelp。
        """
        async for reply in self._wiki_command(event, PROFILES["ys"]):
            yield reply

    @filter.command("sr")
    async def wiki_command_sr(self, event: AstrMessageEvent):
        """sr 名称或问题：查询星穹铁道，返回概览和来源。"""
        async for reply in self._wiki_command(event, PROFILES["sr"]):
            yield reply

    @filter.command("zzz")
    async def wiki_command_zzz(self, event: AstrMessageEvent):
        """zzz 名称或问题：查询绝区零，返回概览和来源。"""
        async for reply in self._wiki_command(event, PROFILES["zzz"]):
            yield reply

    @filter.command("ark")
    async def wiki_command_arknights(self, event: AstrMessageEvent):
        """ark 名称或问题：查询明日方舟，返回概览和来源。"""
        async for reply in self._wiki_command(event, PROFILES["arknights"]):
            yield reply

    @filter.command("zmd")
    async def wiki_command_zmd(self, event: AstrMessageEvent):
        """zmd 名称或问题：查询终末地，返回概览和来源。"""
        async for reply in self._wiki_command(event, PROFILES["zmd"]):
            yield reply

    @filter.command("sts2")
    async def wiki_command_sts2(self, event: AstrMessageEvent):
        """sts2 名称或问题：查询杀戮尖塔2 Spire Codex，返回概览和来源。"""
        async for reply in self._wiki_command(event, PROFILES["sts2"]):
            yield reply

    @filter.command("ww")
    async def wiki_command_ww(self, event: AstrMessageEvent):
        """ww 名称或问题：查询鸣潮百科（库街区官方 + BWIKI 兜底）。"""
        async for reply in self._wiki_command(event, PROFILES["ww"]):
            yield reply

    def _help_text(self):
        lines = []
        for code, profile in PROFILES.items():
            if code not in self.services:
                continue
            line = f"/{profile.command} {profile.name}"
            if code in self._bound_commands:
                command, added = self._bound_commands[code]
                aliases = sorted(added & command.alias)
                if aliases:
                    line += "（别名：" + "、".join(f"/{a}" for a in aliases) + "）"
            lines.append(line)
        games = "\n".join(lines)
        return (
            f"游戏指令：\n{games}\n\n"
            "查询：/游戏指令 名称或完整问题\n"
            "候选：回复编号，或 /游戏指令 编号\n"
            "追问：直接发送问题，或 /游戏指令 问题\n"
            "候选与追问需先查询，且需开启会话上下文。\n\n"
            "管理员指令：\n"
            "/wikiop stats：查看统计\n"
            "/wikiop clear-cache：清理缓存\n"
            "/wikiop doctor：运行诊断\n"
            "/wikiop session on|off：启用或关闭当前会话\n"
            "/wikiop session status|reset：查看或重置会话设置"
        )

    @filter.command("wikihelp", alias={"wiki_help", "WIKIHELP", "WIKI_HELP"})
    async def wiki_command_help(self, event: AstrMessageEvent):
        """wikihelp：查看所有已启用游戏的统一帮助。"""
        if not self._allowed(event):
            yield event.plain_result(
                "当前会话未启用百科查询，请在插件配置中添加本会话。"
            )
            return
        parts = event.message_str.strip().split(maxsplit=1)
        text = self._help_text() if len(parts) < 2 else "用法：/wikihelp"
        await event.send(event.plain_result(text))

    @filter.command("wikiop", alias={"wiki_op", "WIKIOP", "WIKI_OP"})
    async def wiki_command_op(self, event: AstrMessageEvent):
        """wikiop stats|clear-cache|doctor|session：管理员操作入口。"""
        if not event.is_admin():
            yield event.plain_result("该操作仅限 AstrBot 管理员使用。")
            return
        parts = event.message_str.strip().split(maxsplit=1)
        word = parts[1].strip().lower() if len(parts) > 1 else ""
        action = word.split(maxsplit=1)[0] if word else ""
        if action not in ADMIN_WORDS:
            yield event.plain_result(
                "用法：/wikiop stats | clear-cache | doctor | session on|off|status|reset"
            )
            return
        if action != "session" and word != action:
            yield event.plain_result(f"用法：/wikiop {action}")
            return
        async for reply in self._admin_action(event, action):
            yield reply

    async def _tool_search(self, event, query, question, game):
        if not self._allowed(event):
            return {
                "status": "error",
                "code": "disabled",
                "message": "当前会话未启用百科查询。",
            }
        service = self.services.get(game)
        if service is None:
            # Validate the game before charging the caller's rate budget.
            return {
                "status": "error",
                "code": "game_disabled",
                "message": f"{game} 未启用，当前可用：{', '.join(self.services)}。",
            }
        try:
            self._limited(event)
        except WikiError as exc:
            return {"status": "error", "code": exc.code, "message": str(exc)}
        # 与命令路径同一套黑话归一：模型回填的 question 可能带着用户的
        # 平A、满命、现在等原话，不归一就命不中方面词与「（当前）」分节。
        question = normalize_slang(question, service.profile)
        return await self._run(service.search, query, question)

    async def _tool_read(self, event, page_id, section, question, game, source=""):
        if not self._allowed(event):
            return {
                "status": "error",
                "code": "disabled",
                "message": "当前会话未启用百科查询。",
            }
        service = self.services.get(game)
        if service is None:
            return {
                "status": "error",
                "code": "game_disabled",
                "message": f"{game} 未启用，当前可用：{', '.join(self.services)}。",
            }
        try:
            # Reads ride along a search inside one AI turn, so no cooldown.
            self._limited(event, cooldown=False)
        except WikiError as exc:
            return {"status": "error", "code": exc.code, "message": str(exc)}
        # JSON Schema's number type may arrive as an integral float.
        if isinstance(page_id, float) and page_id.is_integer():
            page_id = int(page_id)
        question = normalize_slang(question, service.profile)
        if game == "sts2":
            if source and source != "spirecodex":
                return {
                    "status": "error",
                    "code": "bad_input",
                    "message": "杀戮尖塔2补读请留空 source 或填写 spirecodex。",
                }
            return await self._run(service.read, page_id, question, section)
        if game in {"arknights", "zmd", "ww"} or source:

            async def read_from_source():
                if game not in {"arknights", "zmd", "ww"} and source != "bwiki":
                    raise WikiError("bad_input", "该游戏仅支持 bwiki 来源。")
                if game in {"arknights", "zmd", "ww"}:
                    return await service.read(page_id, question, section, source=source)
                return await service.read(page_id, question, section)

            return await self._run(read_from_source)
        return await self._run(service.read, page_id, question, section)

    @filter.llm_tool(name="wiki_search")
    async def wiki_search(
        self, event: AstrMessageEvent, query: str, question: str, game: str
    ) -> str:
        """查询游戏 Wiki，返回候选条目和相关正文证据。

        用于角色、技能、材料、任务、书籍和剧情知识问题，游戏由 game 指定。
        query 填名称或简短关键词，完整问题填 question。
        question 尽量使用条目用语，如“突破材料”“获取方式”“天赋”“技能”。
        回答需要引用返回的 URL，证据不足时可补查其他候选条目。

        Args:
            query(string): 角色名、昵称、书名、任务名或简短关键词。
            question(string): 用户的完整问题，用于选择相关分节。
            game(string): 游戏代码，可用值见插件配置 games。
        """
        result = await self._tool_search(event, query, question, game)
        return json.dumps(result, ensure_ascii=False)

    @filter.llm_tool(name="wiki_read")
    async def wiki_read(
        self,
        event: AstrMessageEvent,
        page_id: int,
        section: str,
        question: str,
        game: str,
        source: str = "",
    ) -> str:
        """按搜索结果的 page_id 补读 Wiki 指定分节，游戏由 game 指定。

        section 可使用 available_sections 中的分节名，空字符串表示自动选择。

        Args:
            page_id(number): 搜索结果中的整数 page_id。
            section(string): 分节名称，空字符串表示按问题自动筛选。
            question(string): 要解答的问题。
            game(string): 与搜索结果相同的游戏代码。
            source(string): 明日方舟、终末地和鸣潮必须填写搜索返回的 source_key（prts、akedata、kurobbs 或 bwiki），其他游戏可留空。
        """
        result = await self._tool_read(event, page_id, section, question, game, source)
        return json.dumps(result, ensure_ascii=False)

    @filter.llm_tool(name="wiki_compare")
    async def wiki_compare(
        self,
        event: AstrMessageEvent,
        query_a: str,
        query_b: str,
        question: str,
        game: str = "sts2",
    ) -> str:
        """对比两个同类型游戏条目，返回字段差异和社区数据。

        目前仅支持杀戮尖塔2（sts2）；用于“A和B哪个好”“A对比B”等问题。

        Args:
            query_a(string): 第一个条目名称。
            query_b(string): 第二个条目名称。
            question(string): 用户的完整问题，用于判断是否需要进一步解释。
            game(string): 游戏代码，目前仅支持 sts2。
        """
        if not self._allowed(event):
            return json.dumps(
                {
                    "status": "error",
                    "code": "disabled",
                    "message": "当前会话未启用百科查询。",
                },
                ensure_ascii=False,
            )
        service = self.services.get(game)
        if game != "sts2" or service is None or not hasattr(service, "compare"):
            return json.dumps(
                {
                    "status": "error",
                    "code": "unsupported",
                    "message": "wiki_compare 目前仅支持 game=sts2。",
                },
                ensure_ascii=False,
            )
        try:
            self._limited(event)
        except WikiError as exc:
            return json.dumps(
                {"status": "error", "code": exc.code, "message": str(exc)},
                ensure_ascii=False,
            )
        result = await self._run(service.compare, query_a, query_b, question)
        return json.dumps(result, ensure_ascii=False)

    @filter.llm_tool(name="genshin_wiki_search")
    async def genshin_wiki_search(
        self, event: AstrMessageEvent, query: str, question: str
    ) -> str:
        """查询原神 BWIKI，返回候选条目和相关正文证据。

        用于原神角色、技能、材料、任务、书籍和剧情知识问题。
        query 填名称或简短关键词，完整问题填 question。
        question 尽量使用条目用语，如“突破材料”“获取方式”“天赋”“技能”。
        回答需要引用返回的 URL，证据不足时可补查其他候选条目。

        Args:
            query(string): 角色名、昵称、书名、任务名或简短关键词。
            question(string): 用户的完整问题，用于选择相关分节。
        """
        return await self.wiki_search(event, query, question, "ys")

    @filter.llm_tool(name="genshin_wiki_read")
    async def genshin_wiki_read(
        self, event: AstrMessageEvent, page_id: int, section: str, question: str
    ) -> str:
        """按搜索结果的 page_id 补读原神 BWIKI 指定分节。

        section 可使用 available_sections 中的分节名，空字符串表示自动选择。

        Args:
            page_id(number): 搜索结果中的整数 page_id。
            section(string): 分节名称，空字符串表示按问题自动筛选。
            question(string): 要解答的问题。
        """
        return await self.wiki_read(event, page_id, section, question, "ys")
