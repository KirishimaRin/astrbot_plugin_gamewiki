"""Offline coverage for main.py using the same stub modules as the contract check."""

import asyncio
import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from wiki.games import PROFILES
from wiki.limits import Limiter

ROOT = Path(__file__).resolve().parents[1]


def _install_stubs(data_dir: str):
    def install(name, **attrs):
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        sys.modules[name] = module
        return module

    class Event:
        def __init__(self, text="", *, admin=False, origin="test:GroupMessage:1"):
            self.message_str = text
            self._admin = admin
            self.unified_msg_origin = origin
            self.sent = []
            self.stopped = False

        def is_admin(self):
            return self._admin

        def get_sender_id(self):
            return "tester"

        def plain_result(self, text):
            return text

        async def send(self, result):
            self.sent.append(result)

        def stop_event(self):
            self.stopped = True

    def passthrough(*args, **kwargs):
        def decorate(handler):
            return handler

        return decorate

    def command(name, alias=None):
        def decorate(handler):
            handler.command_name = name
            handler.command_aliases = alias or set()
            return handler

        return decorate

    install("astrbot")
    install("astrbot.api", AstrBotConfig=dict, logger=__import__("logging"))
    install(
        "astrbot.api.event",
        AstrMessageEvent=Event,
        filter=SimpleNamespace(
            command=command,
            event_message_type=passthrough,
            EventMessageType=SimpleNamespace(ALL=1),
            llm_tool=passthrough,
            permission_type=passthrough,
            PermissionType=SimpleNamespace(ADMIN=1),
        ),
    )
    install(
        "astrbot.api.star",
        Star=type("Star", (), {"__init__": lambda s, c: None}),
        Context=object,
    )
    install("astrbot.core")
    install("astrbot.core.utils")
    install(
        "astrbot.core.utils.astrbot_path",
        get_astrbot_data_path=lambda: str(data_dir),
    )
    package = install("qa_plugin")
    package.__path__ = [str(ROOT)]
    spec = importlib.util.spec_from_file_location("qa_plugin.main", ROOT / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # Each test replaces the root package, while imported submodules remain
    # cached. Python 3.10 mock.patch traverses parent attributes, so restore the
    # package links that a real import would establish on first load.
    package.wiki = sys.modules["qa_plugin.wiki"]
    package.main = module
    return module, Event


@pytest.fixture()
def plugin():
    with tempfile.TemporaryDirectory() as data_dir:
        module, Event = _install_stubs(data_dir)
        instance = module.GameWiki(
            object(),
            {
                "games": ["ys", "sr"],
                "user_cooldown_seconds": 0,
                # 关注结果内容的用例不叠加“正在查询”提示；提示本身另有专项用例。
                "query_notice": False,
            },
        )
        yield instance, Event, module
        asyncio.run(instance.terminate())


def test_number_clamps_out_of_range_and_bad_values(plugin):
    instance, _, _ = plugin
    assert 2 <= instance.brief_chars <= 1500
    bad = type(instance)(
        object(),
        {"reply_brief_chars": "abc", "reply_question_chars": 99999},
    )
    assert bad.brief_chars == 350
    assert bad.detailed_chars == 2000


@pytest.mark.parametrize(
    "config",
    [{}, {"games": []}, {"games": ["nope", 1]}, {"games": None}, {"games": "ys"}],
)
def test_games_default_and_invalid_config_enable_all_games(plugin, config):
    instance, _, module = plugin
    assert set(instance.services) == {"ys", "sr"}
    configured = type(instance)(object(), config)
    try:
        assert set(configured.services) == set(module.PROFILES)
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        assert schema["games"]["default"] == list(module.PROFILES)
    finally:
        asyncio.run(configured.terminate())


def test_site_checkboxes_and_nickname_rows_follow_profile_order():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    games = schema["games"]
    assert games["type"] == "list" and games["render_type"] == "checkbox"
    assert games["options"] == games["default"] == list(PROFILES)
    assert games["labels"] == [p.name.replace(":", "：") for p in PROFILES.values()]
    start = list(schema).index("games")
    assert list(schema)[start : start + 3] == [
        "games",
        "command_aliases",
        "game_aliases",
    ]
    group = schema["game_aliases"]
    assert group["type"] == "object" and group["description"] == "自定义昵称"
    rows = group["items"]
    assert list(rows) == games["options"]
    assert [row["description"] for row in rows.values()] == games["labels"]
    assert all(row["type"] == "text" and row["default"] == "" for row in rows.values())
    assert schema["aliases"]["invisible"] and schema["aliases"]["type"] == "list"


def test_nicknames_apply_to_each_site_and_its_fallback(plugin):
    _, _, module = plugin
    config = {
        "aliases": ["通用=旧条目", "同名=旧通用", "ys:同名=旧原神", "sr:旧称=流萤"],
        "game_aliases": {
            code: f"同名、别称={p.name}\n独有{code}=新条目"
            for code, p in PROFILES.items()
        },
    }
    instance = module.GameWiki(object(), config)
    try:
        for code, profile in PROFILES.items():
            service = instance.services[code]
            for source in (service, getattr(service, "fallback", service)):
                assert source.aliases["通用"] == "旧条目"
                assert source.aliases["同名"] == source.aliases["别称"] == profile.name
                assert source.aliases[f"独有{code}"] == "新条目"
                assert ("独有ys" in source.aliases) == (code == "ys")
        assert instance.services["sr"].normalize("旧称") == "流萤"
        assert instance.services["ys"].normalize("旧称") == "旧称"
    finally:
        asyncio.run(instance.terminate())


def test_command_alias_fields_prefill_the_seven_example_pairs():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    group = schema["command_aliases"]
    assert group["type"] == "object" and group["description"] == "游戏指令别名"
    assert list(group["items"]) == list(PROFILES)
    assert [row["default"] for row in group["items"].values()] == [
        "原神、原神百科",
        "星铁、星穹铁道",
        "绝区零、绝区",
        "方舟、明日方舟",
        "终末地、明日方舟终末地",
        "杀戮尖塔2、尖塔2",
        "鸣潮、鸣潮百科",
    ]
    for code, profile in PROFILES.items():
        row = group["items"][code]
        assert row["type"] == "string" and "hint" not in row
        assert f"/{profile.command}）" in row["description"]


def test_command_alias_conflicts_reload_and_followup(plugin, monkeypatch):
    instance, Event, module = plugin

    class Command:
        def __init__(self, name, *aliases):
            self.name = name
            self.alias = set(aliases)

        def get_complete_command_names(self):
            return [self.name, *self.alias]

    def handler(code, command, owner=module.__name__):
        return SimpleNamespace(
            handler_module_path=owner,
            handler_name=f"wiki_command_{code}",
            event_filters=[object(), command],
        )

    ys, sr, ww = Command("ys", "已有"), Command("sr"), Command("ww")
    other = Command("外部", "外部别名")
    registry = [
        handler("ys", ys),
        handler("sr", sr),
        handler("ww", ww),
        handler("op", Command("wikiop", "wiki_op")),
        handler("help", Command("wikihelp", "wiki_help")),
        handler("ys", other, "other.plugin"),
    ]
    monkeypatch.setitem(
        sys.modules,
        "astrbot.core.star.star_handler",
        SimpleNamespace(star_handlers_registry=registry),
    )
    instance._command_aliases = {
        "ys": "/原神、原神，技能; 共享, WIKIOP wiki_help sr 外部 外部别名 1 无效=名字",
        "sr": "星铁 共享；／星穹铁道",
        "ww": "鸣潮",
    }

    async def check():
        await instance.initialize()
        assert ys.alias == {"已有", "原神", "技能", "共享"}
        assert sr.alias == {"星铁", "星穹铁道"}
        assert not ww.alias and other.alias == {"外部别名"}
        assert "/星铁" in instance._help_text()
        service = instance.services["ys"]
        service.search = AsyncMock(return_value=_wiki_page())
        service.read = AsyncMock(return_value=_wiki_page())
        await _collect(instance.wiki_command_ys(Event("原神 纳西妲")))
        event = Event("技能")
        event.is_at_or_wake_command = True
        await instance.wiki_followup(event)
        assert not event.stopped
        service.read.assert_not_awaited()
        instance._command_aliases = {"sr": "铁道", "ys": None}
        await instance.initialize()
        assert ys.alias == {"已有"} and sr.alias == {"铁道"}
        assert "/星铁" not in instance._help_text()
        instance._command_aliases = {}
        await instance.initialize()
        assert not sr.alias

    asyncio.run(check())


def test_sts2_command_and_tool_use_the_real_service(plugin):
    instance, Event, module = plugin
    relic = {
        "id": "BURNING_BLOOD",
        "name": "燃烧之血",
        "description": "在战斗结束时，回复[green]6[/green]点生命。",
        "rarity": "初始遗物",
        "pool": "ironclad",
        "image_url": "/static/images/relics/burning_blood.webp",
    }

    def handler(request):
        path = request.url.path
        if path == "/api/changelogs":
            return httpx.Response(200, json=[{"game_version": "1.3.1"}])
        if path == "/api/search":
            return httpx.Response(
                200,
                json={
                    "categories": [
                        {
                            "kind": "relic",
                            "items": [
                                {
                                    "name": "燃烧之血",
                                    "path": "/relics/burning_blood",
                                    "subtitle": "初始遗物 · ironclad",
                                }
                            ],
                        }
                    ]
                },
            )
        if path in {"/api/relics", "/api/relics/burning_blood"}:
            payload = [relic] if path == "/api/relics" else relic
            return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"detail": "Not Found"})

    client = module.SpireCodexClient(
        instance.cache, timeout=2, transport=httpx.MockTransport(handler)
    )
    service = module.SpireCodexService(client, timeout=2)
    instance.services["sts2"] = service

    async def check():
        try:
            event = Event("sts2 燃烧之血 效果")
            assert [r async for r in instance.wiki_command_sts2(event)] == []
            assert "燃烧之血" in event.sent[-1]
            assert "6" in event.sent[-1]
            page_id = next(iter(service._known))
            result = json.loads(
                await instance.wiki_read(Event(), page_id, "", "效果", "sts2")
            )
            assert result["status"] == "ok"
            assert result["title"] == "燃烧之血"
        finally:
            await client.close()

    asyncio.run(check())


def test_sts2_chinese_sources_can_be_disabled(plugin):
    instance, _, _ = plugin
    enabled = type(instance)(object(), {"games": ["sts2"]})
    disabled = type(instance)(
        object(), {"games": ["sts2"], "sts2_chinese_sources": False}
    )
    try:
        assert enabled.services["sts2"].chinese is not None
        assert disabled.services["sts2"].chinese is None
    finally:
        asyncio.run(enabled.terminate())
        asyncio.run(disabled.terminate())


def test_sts2_custom_base_is_passed_to_client_and_service(plugin):
    instance, _, _ = plugin
    configured = type(instance)(
        object(),
        {"games": ["sts2"], "spire_codex_base": "https://example.test"},
    )
    try:
        assert configured.services["sts2"].base == "https://example.test"
        assert configured.clients[0].api == "https://example.test"
    finally:
        asyncio.run(configured.terminate())


def test_existing_games_subset_is_preserved_and_duplicates_are_ignored(plugin):
    instance, _, _ = plugin
    configured = type(instance)(object(), {"games": ["ys", "ys", "sr", "invalid"]})
    try:
        assert list(configured.services) == ["ys", "sr"]
        assert len(configured.clients) == 2
    finally:
        asyncio.run(configured.terminate())


def test_shared_cache_instance_across_clients(plugin):
    instance, _, _ = plugin
    assert instance.clients[0].cache is instance.clients[1].cache


def test_session_overrides_take_precedence(plugin):
    instance, Event, _ = plugin
    event = Event("", origin="test:GroupMessage:9")
    instance.session_overrides["test:GroupMessage:9"] = False
    assert instance._allowed(event) is False
    instance.session_overrides["test:GroupMessage:9"] = True
    assert instance._allowed(event) is True
    del instance.session_overrides["test:GroupMessage:9"]
    assert instance._allowed(event) is True, "no whitelist configured"
    instance.sessions = {"test:GroupMessage:1"}
    assert instance._allowed(Event("", origin="test:GroupMessage:2")) is False


def test_admin_bypasses_rate_limit(plugin):
    from wiki.models import WikiError

    instance, Event, _ = plugin
    instance.limiter = Limiter(cooldown=0, per_user=1, per_minute=1)
    for _ in range(5):
        instance._limited(Event("", admin=True))
    normal = Event("", admin=False)
    instance._limited(normal)
    with pytest.raises(WikiError):
        instance._limited(Event("", admin=False))


def test_tool_search_does_not_charge_disabled_games(plugin):
    instance, Event, _ = plugin
    calls = []

    def fake_limited(event, cooldown=True):
        calls.append(1)

    instance._limited = fake_limited
    result = asyncio.run(instance._tool_search(Event(), "x", "y", "zmd"))
    assert result["code"] == "game_disabled"
    assert not calls, "disabled games must not consume the rate budget"


def test_tool_read_converts_integral_float_page_id(plugin):
    instance, Event, _ = plugin
    captured = {}

    async def fake_read(page_id, question, section):
        captured["page_id"] = page_id
        return {"status": "ok"}

    instance.services["ys"].read = fake_read
    result = asyncio.run(instance._tool_read(Event(), 42.0, "", "问题", "ys"))
    assert result["status"] == "ok"
    assert captured["page_id"] == 42 and isinstance(captured["page_id"], int)


def test_run_maps_errors_for_the_user(plugin):
    instance, _, _ = plugin

    async def boom():
        raise ValueError("x")

    result = asyncio.run(instance._run(boom))
    assert result["status"] == "error" and result["code"] == "internal"

    async def timeout():
        raise asyncio.TimeoutError()

    result = asyncio.run(instance._run(timeout))
    assert result["code"] == "timeout"


def test_stats_text_lists_games(plugin):
    instance, _, _ = plugin
    text = instance._stats_text()
    assert "百科运行统计" in text and "[ys]" in text and "[sr]" in text


def test_session_override_persists_to_data_dir(plugin):
    instance, Event, _ = plugin

    async def admin(arg):
        event = Event(f"wikiop session {arg}", origin="test:GroupMessage:7", admin=True)
        async for _ in instance._admin_action(event, "session"):
            pass
        return event

    asyncio.run(admin("off"))
    assert instance.session_overrides["test:GroupMessage:7"] is False
    assert instance._allowed(Event("", origin="test:GroupMessage:7")) is False
    asyncio.run(admin("on"))
    assert instance.session_overrides["test:GroupMessage:7"] is True
    assert instance._allowed(Event("", origin="test:GroupMessage:7")) is True
    assert json.loads(
        (instance.data_dir / "session-overrides.json").read_text(encoding="utf-8")
    ) == {"test:GroupMessage:7": True}


@pytest.mark.parametrize("game", ["ys", "sr", "zzz", "arknights", "zmd", "sts2"])
def test_op_can_disable_inspect_and_restore_game_sessions(plugin, game):
    instance, Event, module = plugin
    profile = module.PROFILES[game]

    async def check():
        handler = getattr(instance, f"wiki_command_{game}")
        instance._limited = lambda *args, **kwargs: pytest.fail("admin consumed quota")
        for argument, expected in (("off", False), ("status", False), ("on", True)):
            event = Event(f"wikiop session {argument}", admin=True)
            assert [r async for r in instance.wiki_command_op(event)] == []
            assert instance.session_overrides[event.unified_msg_origin] is expected
            assert len(event.sent) == 1
            assert ("开启" if expected else "关闭") in event.sent[0]
            if not expected:
                query = Event(f"{profile.command} 纳西妲")
                assert "未启用" in [r async for r in handler(query)][0]

        denied = Event("wikiop session off")
        assert "管理员" in [r async for r in instance.wiki_command_op(denied)][0]
        assert instance._allowed(denied)
        invalid = Event("wikiop session invalid", admin=True)
        assert [r async for r in instance.wiki_command_op(invalid)] == []
        assert "用法：/wikiop session" in invalid.sent[0]
        status = Event("wikiop session", admin=True)
        assert [r async for r in instance.wiki_command_op(status)] == []
        assert "开启" in status.sent[0]

    asyncio.run(check())


@pytest.mark.parametrize("layout", ["fresh", "legacy", "new", "both", "canonical"])
def test_session_switch_survives_reload_for_all_directory_layouts(plugin, layout):
    instance, Event, module = plugin
    root = Path(module.get_astrbot_data_path()) / "plugin_data"
    if layout in {"legacy", "both"}:
        (root / "genshinimpactsearch").mkdir(parents=True)
    if layout in {"new", "both"}:
        (root / "gamewiki").mkdir(parents=True)
    if layout == "canonical":
        for name in ("astrbot_plugin_gamewiki", "gamewiki", "genshinimpactsearch"):
            (root / name).mkdir(parents=True)

    async def check():
        first = type(instance)(object(), {})
        second = None
        try:
            event = Event("wikiop session off", admin=True)
            assert [r async for r in first.wiki_command_op(event)] == []
            selected = (
                "genshinimpactsearch"
                if layout == "legacy"
                else "gamewiki"
                if layout in {"new", "both"}
                else "astrbot_plugin_gamewiki"
            )
            assert first.data_dir == root / selected
            assert (first.data_dir / "session-overrides.json").is_file()
            await first.cache.put("upgrade-check", {"kept": True}, 60)
            fonts = first.data_dir / "fonts"
            fonts.mkdir()
            (fonts / "override.ttf").write_bytes(b"existing-font-override")
            second = type(instance)(object(), {})
            assert not second._allowed(event)
            assert await second.cache.get("upgrade-check") == {"kept": True}
            assert (second.data_dir / "fonts" / "override.ttf").read_bytes() == (
                b"existing-font-override"
            )
        finally:
            await first.terminate()
            if second:
                await second.terminate()

    asyncio.run(check())


@pytest.mark.parametrize("raw", ["[]", "null", '"text"', "{invalid"])
def test_invalid_session_file_does_not_break_startup(plugin, raw):
    instance, _, _ = plugin
    instance.data_dir.mkdir(parents=True)
    (instance.data_dir / "session-overrides.json").write_text(raw, encoding="utf-8")
    assert instance._load_session_overrides(instance.data_dir) == {}


def test_session_file_accepts_only_boolean_values(plugin):
    instance, _, _ = plugin
    instance.data_dir.mkdir(parents=True)
    (instance.data_dir / "session-overrides.json").write_text(
        json.dumps({"off": False, "on": True, "string": "false", "number": 1}),
        encoding="utf-8",
    )
    assert instance._load_session_overrides(instance.data_dir) == {
        "off": False,
        "on": True,
    }


def test_failed_session_save_keeps_previous_file_and_notifies_admin(plugin):
    instance, Event, _ = plugin
    assert instance._save_session_overrides(instance.data_dir)
    original = (instance.data_dir / "session-overrides.json").read_bytes()

    async def check():
        event = Event("wikiop session off", admin=True)
        with patch.object(Path, "replace", side_effect=OSError("read-only")):
            assert [r async for r in instance.wiki_command_op(event)] == []
        assert "仅本次运行生效" in event.sent[0]
        assert not instance._allowed(event)
        assert (instance.data_dir / "session-overrides.json").read_bytes() == original

    asyncio.run(check())


@pytest.mark.parametrize("error", ["wiki", "timeout", "unexpected", "long_input"])
def test_public_command_sends_error_reply_without_secondary_exception(plugin, error):
    instance, Event, module = plugin
    errors = {
        "wiki": module.WikiError("upstream", "模拟上游错误"),
        "timeout": asyncio.TimeoutError(),
        "unexpected": RuntimeError("模拟异常"),
    }
    if error != "long_input":
        instance.services["ys"].search = AsyncMock(side_effect=errors[error])
    text = "名" * 301 if error == "long_input" else "纳西妲"
    event = Event(f"ys {text}")
    replies = asyncio.run(_collect(instance.wiki_command_ys(event)))
    assert replies == []
    expected = {
        "wiki": "模拟上游错误",
        "timeout": "查询超时",
        "unexpected": "百科查询异常",
        "long_input": "1–300",
    }
    assert len(event.sent) == 1 and expected[error] in event.sent[0]


async def _collect(handler):
    return [reply async for reply in handler]


def _wiki_page(title="纳西妲", page_id=42):
    return {
        "status": "ok",
        "title": title,
        "page_id": page_id,
        "url": f"https://wiki.biligame.com/ys/{title}",
        "available_sections": ["突破", "元素战技"],
        "evidence": [{"section": "突破", "text": "需要劫波莲。"}],
    }


@pytest.mark.parametrize("game", ["ys", "sr", "zzz", "arknights", "zmd", "sts2"])
def test_numbered_choices_and_plain_followups_use_selected_page_id(plugin, game):
    instance, Event, module = plugin
    search = AsyncMock(
        return_value={
            "status": "needs_choice",
            "query": "测试",
            "question": "突破材料",
            "candidates": [
                {"title": "目标角色", "page_id": 9, "url": "https://example.test/9"}
            ],
        }
    )
    read = AsyncMock(return_value=_wiki_page("目标角色", 9))
    instance.services[game] = SimpleNamespace(search=search, read=read)
    handler = getattr(instance, f"wiki_command_{game}")
    command = module.PROFILES[game].command

    async def check():
        query = Event(f"{command} 测试 突破材料")
        assert [r async for r in handler(query)] == []
        assert "1. 目标角色" in query.sent[0] and "2分钟内回复编号" in query.sent[0]
        choice = Event("1")
        await instance.wiki_followup(choice)
        assert choice.stopped and choice.message_str == "1"
        read.assert_awaited_once_with(9, "突破材料")
        assert "已选择【目标角色】" in choice.sent[0]
        followup = Event("战技10级呢")
        await instance.wiki_followup(followup)
        assert followup.stopped
        assert "继续查询【目标角色】" in followup.sent[0]
        assert read.await_args.args == (9, "战技10级呢")
        command_followup = Event(f"{command} 突破材料呢")
        assert [r async for r in handler(command_followup)] == []
        assert read.await_args.args == (9, "突破材料呢")
        assert search.await_count == 1

    asyncio.run(check())


@pytest.mark.parametrize("source", ["prts", "bwiki"])
def test_ark_candidates_and_followups_keep_their_source(plugin, source):
    instance, Event, module = plugin
    candidates = {
        "status": "needs_choice",
        "query": "测试",
        "question": "技能",
        "candidates": [
            {"title": "能天使", "page_id": 7, "url": "https://example.test/7"}
        ],
    }
    primary = SimpleNamespace(
        aliases={},
        search=AsyncMock(return_value=candidates),
        read=AsyncMock(return_value=_wiki_page("能天使", 7)),
    )
    backup = SimpleNamespace(
        aliases={},
        search=AsyncMock(return_value=candidates),
        read=AsyncMock(return_value=_wiki_page("能天使", 7)),
    )
    if source == "bwiki":
        primary.search.return_value = {"status": "not_found"}
    instance.services["arknights"] = module.ArknightsSources(primary, backup)

    async def check():
        initial = Event("ark 测试 技能")
        await _collect(instance.wiki_command_arknights(initial))
        if source == "bwiki":
            assert "已改用明日方舟 BWIKI" in initial.sent[0]
        chosen = Event("1")
        await instance.wiki_followup(chosen)
        followup = Event("技能3倍率")
        await instance.wiki_followup(followup)
        selected, other = (primary, backup) if source == "prts" else (backup, primary)
        assert selected.read.await_count == 2
        assert selected.read.await_args.args == (7, "技能3倍率", "")
        other.read.assert_not_awaited()
        assert instance.recent_sources["arknights"] == source

    asyncio.run(check())


def test_ark_tool_reads_require_explicit_source(plugin):
    instance, Event, module = plugin
    profile = PROFILES["arknights"]
    primary = SimpleNamespace(
        aliases={}, profile=profile, read=AsyncMock(return_value=_wiki_page())
    )
    backup = SimpleNamespace(
        aliases={}, profile=profile, read=AsyncMock(return_value=_wiki_page())
    )
    instance.services["arknights"] = module.ArknightsSources(primary, backup)

    async def check():
        result = json.loads(
            await instance.wiki_read(Event(), 42, "", "技能", "arknights")
        )
        assert result["code"] == "bad_input"
        primary.read.assert_not_awaited()
        backup.read.assert_not_awaited()
        result = json.loads(
            await instance.wiki_read(Event(), 42, "", "技能", "arknights", "bwiki")
        )
        assert result["source_key"] == "bwiki"
        backup.read.assert_awaited_once_with(42, "技能", "")
        primary.read.assert_not_awaited()

    asyncio.run(check())


def test_choices_are_isolated_and_do_not_consume_unrelated_messages(plugin):
    instance, Event, _ = plugin
    service = instance.services["ys"]
    service.search = AsyncMock(
        return_value={
            "status": "needs_choice",
            "query": "测试",
            "question": "技能",
            "candidates": [
                {"title": "角色", "page_id": 9, "url": "https://example.test/9"}
            ],
        }
    )
    service.read = AsyncMock(return_value=_wiki_page("角色", 9))

    async def check():
        await _collect(instance.wiki_command_ys(Event("ys 测试 技能")))
        other_user = Event("1")
        other_user.get_sender_id = lambda: "other-user"
        other_group = Event("1", origin="other:GroupMessage:2")
        for event in (other_user, other_group, Event("天气怎么样"), Event("/ys 1")):
            await instance.wiki_followup(event)
            assert not event.stopped and not event.sent
        invalid = Event("ys 2")
        assert "1–1" in (await _collect(instance.wiki_command_ys(invalid)))[0]
        wrong_game = Event("sr 1")
        assert "属于原神" in (await _collect(instance.wiki_command_sr(wrong_game)))[0]
        service.read.assert_not_awaited()
        assert service.search.await_count == 1
        correct = Event("ys 1")
        assert await _collect(instance.wiki_command_ys(correct)) == []
        assert "已选择" in correct.sent[0]

    asyncio.run(check())


def test_expired_choices_and_topic_cannot_be_reused(plugin):
    instance, Event, _ = plugin
    service = instance.services["ys"]
    service.search = AsyncMock(return_value=_wiki_page())
    service.read = AsyncMock()

    async def check():
        with patch("qa_plugin.wiki.conversation.time.monotonic", return_value=100):
            await _collect(instance.wiki_command_ys(Event("ys 纳西妲")))
        with patch("qa_plugin.wiki.conversation.time.monotonic", return_value=701):
            event = Event("突破材料呢")
            await instance.wiki_followup(event)
            assert not event.sent and not event.stopped
            reply = await _collect(instance.wiki_command_ys(Event("ys 突破材料呢")))
            assert "上下文已过期" in reply[0]
            reply = await _collect(instance.wiki_command_ys(Event("ys 1")))
            assert "候选已过期" in reply[0]
        service.read.assert_not_awaited()

    asyncio.run(check())


def test_explicit_new_entity_and_game_replace_topic_without_leaking_context(plugin):
    instance, Event, _ = plugin
    instance.services["ys"].search = AsyncMock(return_value=_wiki_page())
    instance.services["ys"].read = AsyncMock()
    instance.services["sr"].search = AsyncMock(return_value=_wiki_page("流萤", 7))
    instance.services["sr"].read = AsyncMock(return_value=_wiki_page("流萤", 7))

    async def check():
        await _collect(instance.wiki_command_ys(Event("ys 纳西妲")))
        wrong = await _collect(instance.wiki_command_sr(Event("sr 突破材料呢")))
        assert "已切换" in wrong[0]
        instance.services["sr"].read.assert_not_awaited()
        no_topic = Event("突破材料呢")
        await instance.wiki_followup(no_topic)
        assert not no_topic.stopped and not no_topic.sent
        await _collect(instance.wiki_command_sr(Event("sr 流萤")))
        followup = Event("战技10级呢")
        await instance.wiki_followup(followup)
        assert "流萤" in followup.sent[0] and "崩坏" in followup.sent[0]
        instance.services["sr"].read.assert_awaited_once_with(7, "战技10级呢")
        instance.services["ys"].read.assert_not_awaited()

    asyncio.run(check())


def test_candidate_expiration_and_missing_sender_do_not_share_state(plugin):
    instance, Event, _ = plugin
    instance.services["ys"].search = AsyncMock(
        return_value={
            "status": "needs_choice",
            "query": "测试",
            "question": "",
            "candidates": [
                {"title": "角色", "page_id": 9, "url": "https://example.test/9"}
            ],
        }
    )
    instance.services["ys"].read = AsyncMock()

    async def check():
        unknown = Event("ys 测试")
        unknown.get_sender_id = lambda: ""
        await _collect(instance.wiki_command_ys(unknown))
        assert "2分钟内回复编号" not in unknown.sent[0]
        assert not instance.conversations._entries
        with patch("qa_plugin.wiki.conversation.time.monotonic", return_value=100):
            await _collect(instance.wiki_command_ys(Event("ys 测试")))
        with patch("qa_plugin.wiki.conversation.time.monotonic", return_value=221):
            plain = Event("1")
            await instance.wiki_followup(plain)
            assert not plain.stopped and not plain.sent
            reply = await _collect(instance.wiki_command_ys(Event("ys 1")))
            assert "候选已过期" in reply[0]
        instance.services["ys"].read.assert_not_awaited()

    asyncio.run(check())


def test_conversation_toggle_and_limits_apply_to_plain_replies(plugin):
    instance, Event, _ = plugin
    service = instance.services["ys"]
    service.search = AsyncMock(return_value=_wiki_page())
    service.read = AsyncMock(return_value=_wiki_page())

    async def check():
        await _collect(instance.wiki_command_ys(Event("ys 纳西妲")))
        instance.conversation_enabled = False
        event = Event("突破材料呢")
        await instance.wiki_followup(event)
        assert not event.stopped and not event.sent
        instance.conversation_enabled = True
        instance.limiter = type(instance.limiter)(cooldown=0, per_user=1)
        instance._limited(Event(""))
        limited = Event("突破材料呢")
        await instance.wiki_followup(limited)
        assert limited.stopped and "上限" in limited.sent[0]
        service.read.assert_not_awaited()
        instance.session_overrides[limited.unified_msg_origin] = False
        disabled = Event("突破材料呢")
        await instance.wiki_followup(disabled)
        assert not disabled.stopped and not disabled.sent

    asyncio.run(check())


def test_doctor_handles_provider_timeout_and_cache_failure(plugin):
    instance, Event, _ = plugin
    instance.model_timeout = 0.01
    instance.cache.health = AsyncMock(
        return_value={
            "readable": False,
            "writable": False,
            "entries": 0,
            "bytes": 0,
        }
    )

    async def slow(**kwargs):
        await asyncio.sleep(1)

    instance.context = SimpleNamespace(get_current_chat_provider_id=slow)
    event = Event("wikiop doctor", admin=True)
    assert asyncio.run(_collect(instance.wiki_command_op(event))) == []
    assert "读取失败" in event.sent[0] and "缓存读取：失败" in event.sent[0]


@pytest.mark.parametrize("whitelist_allows", [False, True])
def test_session_reset_restores_config_and_persists(plugin, whitelist_allows):
    instance, Event, _ = plugin
    event = Event("wikiop session reset", admin=True)
    instance.sessions = {event.unified_msg_origin} if whitelist_allows else {"other"}
    instance.session_overrides[event.unified_msg_origin] = not whitelist_allows
    assert asyncio.run(_collect(instance.wiki_command_op(event))) == []
    assert instance._allowed(event) is whitelist_allows
    assert "跟随配置" in event.sent[0] and "配置白名单" in event.sent[0]
    assert instance._load_session_overrides(instance.data_dir) == {}


def test_doctor_is_admin_only_local_and_reports_degradation(plugin):
    instance, Event, _ = plugin
    provider = AsyncMock(return_value="configured-provider")
    instance.context = SimpleNamespace(get_current_chat_provider_id=provider)
    instance.recent_outcomes["ys"] = "overview_rejected"
    for client in instance.clients:
        client._fetch = AsyncMock(side_effect=AssertionError("unexpected network"))

    async def check():
        denied = await _collect(instance.wiki_command_op(Event("wikiop doctor")))
        assert "管理员" in denied[0]
        provider.assert_not_awaited()
        event = Event("wikiop doctor", admin=True)
        instance.session_overrides[event.unified_msg_origin] = False
        assert await _collect(instance.wiki_command_op(event)) == []
        assert "ys, sr" in event.sent[0]
        assert "缓存读取：正常" in event.sent[0] and "目录写入：正常" in event.sent[0]
        assert "未验证实际调用" in event.sent[0] and "数字校验" in event.sent[0]
        assert "关闭" in event.sent[0]
        for client in instance.clients:
            client._fetch.assert_not_awaited()
        provider.side_effect = RuntimeError("private-provider-detail")
        event = Event("wikiop doctor", admin=True)
        await _collect(instance.wiki_command_op(event))
        assert (
            "读取失败" in event.sent[0]
            and "private-provider-detail" not in event.sent[0]
        )

    asyncio.run(check())


def test_clear_cache_clears_shared_http_cache_once(plugin):
    instance, Event, _ = plugin
    instance.cache.clear = AsyncMock(return_value=7)
    for service in instance.services.values():
        service.clear_parse_cache = AsyncMock(return_value=2)
    replies = asyncio.run(
        _collect(instance.wiki_command_op(Event("wikiop clear-cache", admin=True)))
    )
    instance.cache.clear.assert_awaited_once()
    assert "HTTP 条目 7 条" in replies[0] and "已解析页面 4 个" in replies[0]
    for service in instance.services.values():
        service.clear_parse_cache.assert_awaited_once()


def test_entry_image_is_sent_once_per_topic_window(plugin):
    import contextlib

    instance, Event, module = plugin
    downloads = []

    @contextlib.asynccontextmanager
    async def fake_image(url, cache=None):
        downloads.append(url)
        yield "/tmp/fake-portrait.jpg"

    event = Event("")
    event.image_result = lambda path: ("image", path)
    with patch.object(module, "prepared_image", fake_image):
        asyncio.run(instance._send_entry_image(event, "https://example.org/a.png"))
        asyncio.run(instance._send_entry_image(event, "https://example.org/a.png"))
        asyncio.run(instance._send_entry_image(event, "https://example.org/b.png"))
    assert downloads == ["https://example.org/a.png", "https://example.org/b.png"]


def test_failed_image_send_is_not_marked_as_sent(plugin):
    import contextlib

    instance, Event, module = plugin

    @contextlib.asynccontextmanager
    async def failing_image(url, cache=None):
        raise RuntimeError("download failed")
        yield ""

    event = Event("")
    with patch.object(module, "prepared_image", failing_image):
        asyncio.run(instance._send_entry_image(event, "https://example.org/a.png"))
    assert not instance._recent_images


def test_evidence_card_is_rendered_locally_and_sent(plugin):
    instance, Event, module = plugin
    event = Event("")
    event.image_result = lambda path: ("image", path)
    accent = (196, 148, 38)

    def fake_render(title, source, sections, accent_arg=(), *, font_dir=None):
        assert title == "汤汤" and source == "终末地 AKEData"
        assert sections == [("战技", "伤害 320%")]
        assert accent_arg == accent
        assert font_dir == instance.data_dir / "fonts"
        return b"\x89PNG-fake"

    with patch.object(module, "render_card", fake_render):
        asyncio.run(
            instance._send_card(
                event,
                {
                    "title": "汤汤",
                    "source": "终末地 AKEData",
                    "sections": [("战技", "伤害 320%")],
                },
                accent,
            )
        )
    assert event.sent == [("image", str(event.sent[0][1]))]


def test_evidence_card_carries_the_game_accent(plugin):
    from wiki.games import PROFILES

    instance, Event, module = plugin
    service = instance.services["ys"]
    service.search = AsyncMock(return_value=_wiki_page())
    provider = AsyncMock(return_value="configured-provider")
    instance.context = SimpleNamespace(
        get_current_chat_provider_id=provider,
        llm_generate=AsyncMock(
            return_value=SimpleNamespace(completion_text="需要劫波莲。")
        ),
    )
    event = Event("ys 纳西妲 突破")
    event.image_result = lambda path: ("image", path)
    captured = {}

    def fake_render(title, source, sections, accent=(), *, font_dir=None):
        captured["accent"] = accent
        return b"\x89PNG-fake"

    with patch.object(module, "render_card", fake_render):
        asyncio.run(_collect(instance.wiki_command_ys(event)))
    assert captured["accent"] == PROFILES["ys"].accent
    assert len(event.sent) == 2 and event.sent[1][0] == "image"


def test_evidence_card_is_skipped_when_the_reply_falls_back_to_excerpt(plugin):
    instance, Event, module = plugin
    service = instance.services["ys"]
    service.search = AsyncMock(return_value=_wiki_page())
    # object() context makes every model call fail, forcing the excerpt path.
    event = Event("ys 纳西妲突破")
    event.image_result = lambda path: ("image", path)

    with patch.object(module, "render_card") as render:
        asyncio.run(_collect(instance.wiki_command_ys(event)))
    render.assert_not_called()
    assert len(event.sent) == 1 and "劫波莲" in event.sent[0]


def test_evidence_card_without_font_or_on_error_sends_nothing(plugin):
    instance, Event, module = plugin
    event = Event("")
    with patch.object(module, "render_card", lambda *a, **kw: None):
        asyncio.run(
            instance._send_card(event, {"title": "t", "source": "s", "sections": []})
        )
    with patch.object(
        module, "render_card", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("x"))
    ):
        asyncio.run(
            instance._send_card(event, {"title": "t", "source": "s", "sections": []})
        )
    assert event.sent == []


def test_doctor_reports_the_plugin_directory_font(plugin):
    instance, Event, module = plugin
    regular = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not regular.exists():
        pytest.skip("no font for the local font directory check")
    directory = instance.data_dir / "fonts"
    directory.mkdir(parents=True)
    font = directory / "MiSans-Regular.ttf"
    font.write_bytes(regular.read_bytes())
    text = asyncio.run(instance._doctor_text(Event("wikiop doctor")))
    assert str(directory) in text
    assert str(font) in text
    assert "DejaVu Sans" in text


def test_tool_search_normalizes_question_slang(plugin):
    # AI 工具路径与命令路径同一套黑话归一，README 的自然语言示例
    # （"纳西妲平A倍率"）在工具路径同样命中原神普攻分节。
    instance, Event, _ = plugin
    captured = {}

    async def fake_search(query, question=""):
        captured["question"] = question
        return {"status": "ok"}

    instance.services["ys"].search = fake_search
    result = asyncio.run(
        instance._tool_search(Event(), "纳西妲", "纳西妲平A倍率", "ys")
    )
    assert result["status"] == "ok"
    assert captured["question"] == "纳西妲普攻倍率"


def test_tool_read_normalizes_question_slang(plugin):
    instance, Event, module = plugin
    captured = {}

    async def fake_read(page_id, question, section):
        captured["question"] = question
        return {"status": "ok"}

    instance.services["ys"].read = fake_read
    result = asyncio.run(instance._tool_read(Event(), 42, "", "满命效果", "ys"))
    assert result["status"] == "ok"
    assert captured["question"] == "命之座效果"

    # 双源游戏走 SourceRouter，profile 取自主源服务。
    async def router_read(page_id, question, section, source=""):
        captured["question"] = question
        return {"status": "ok", "source_key": source}

    ark_profile = PROFILES["arknights"]
    instance.services["arknights"] = module.ArknightsSources(
        SimpleNamespace(aliases={}, profile=ark_profile, read=router_read),
        SimpleNamespace(aliases={}, profile=ark_profile, read=router_read),
    )
    result = asyncio.run(
        instance._tool_read(Event(), 42, "", "专三材料", "arknights", "prts")
    )
    assert result["source_key"] == "prts"
    assert captured["question"] == "专精材料"


def test_schema_declares_model_provider_default(plugin):
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["model_provider"]["type"] == "string"
    assert schema["model_provider"]["default"] == ""
    # WebUI 用官方提供商选择器渲染下拉框；留空=跟随会话模型。
    assert schema["model_provider"]["_special"] == "select_provider"


def test_configured_model_overrides_the_session_model(plugin):
    instance, Event, _ = plugin
    configured = type(instance)(
        object(),
        {"games": ["ys"], "user_cooldown_seconds": 0, "model_provider": "my-model"},
    )
    try:
        configured.services["ys"].search = AsyncMock(return_value=_wiki_page())
        session = AsyncMock(return_value="session-model")
        llm = AsyncMock(return_value=SimpleNamespace(completion_text="需要劫波莲。"))
        configured.context = SimpleNamespace(
            get_current_chat_provider_id=session, llm_generate=llm
        )
        asyncio.run(_collect(configured.wiki_command_ys(Event("ys 纳西妲 突破"))))
        assert llm.await_args.kwargs["chat_provider_id"] == "my-model"
        session.assert_not_awaited()
    finally:
        asyncio.run(configured.terminate())


def test_configured_model_falls_back_to_the_session_model(plugin):
    instance, Event, _ = plugin
    configured = type(instance)(
        object(),
        {"games": ["ys"], "user_cooldown_seconds": 0, "model_provider": "my-model"},
    )
    try:
        configured.services["ys"].search = AsyncMock(return_value=_wiki_page())
        session = AsyncMock(return_value="session-model")
        llm = AsyncMock(
            side_effect=[
                RuntimeError("unknown provider"),
                SimpleNamespace(completion_text="需要劫波莲。"),
            ]
        )
        configured.context = SimpleNamespace(
            get_current_chat_provider_id=session, llm_generate=llm
        )
        asyncio.run(_collect(configured.wiki_command_ys(Event("ys 纳西妲 突破"))))
        assert [call.kwargs["chat_provider_id"] for call in llm.await_args_list] == [
            "my-model",
            "session-model",
        ]
        assert configured.model_fallback_hits == 1
    finally:
        asyncio.run(configured.terminate())


def test_doctor_reports_the_configured_model(plugin):
    instance, Event, _ = plugin
    instance.model_provider = "my-model"
    instance.model_fallback_hits = 2
    instance.context = SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="session-model")
    )
    text = asyncio.run(instance._doctor_text(Event()))
    assert "插件模型：固定使用 my-model" in text
    assert "已回退会话模型 2 次" in text


def test_zmd_tool_read_uses_the_endfield_profile(plugin):
    """EndfieldSources.profile 取自主源；AkeService 必须带 profile 契约。"""
    instance, Event, _ = plugin
    configured = type(instance)(
        object(), {"games": ["zmd"], "user_cooldown_seconds": 0}
    )
    try:
        router = configured.services["zmd"]
        assert router.profile.code == "zmd"
        captured = {}

        async def fake_read(page_id, question, section):
            captured["question"] = question
            return {"status": "ok", "title": "祀"}

        router.primary.read = fake_read
        result = asyncio.run(
            configured._tool_read(Event(), 123, "", "满潜", "zmd", "akedata")
        )
        assert result["status"] == "ok"
        assert captured["question"] == "潜能"
    finally:
        asyncio.run(configured.terminate())


def test_query_notice_precedes_the_answer(plugin):
    instance, Event, _ = plugin
    configured = type(instance)(
        object(),
        {"games": ["ys"], "user_cooldown_seconds": 0, "image_reply": False},
    )
    try:
        configured.services["ys"].search = AsyncMock(return_value=_wiki_page())
        configured.context = SimpleNamespace(
            get_current_chat_provider_id=AsyncMock(return_value="p"),
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(completion_text="需要劫波莲。")
            ),
        )
        event = Event("ys 纳西妲 突破")
        asyncio.run(_collect(configured.wiki_command_ys(event)))
        assert event.sent[0] == "正在查询原神百科，请稍候…"
        assert len(event.sent) == 2 and "劫波莲" in event.sent[1]
    finally:
        asyncio.run(configured.terminate())


def test_query_notice_can_be_disabled(plugin):
    instance, Event, _ = plugin
    configured = type(instance)(
        object(),
        {
            "games": ["ys"],
            "user_cooldown_seconds": 0,
            "image_reply": False,
            "query_notice": False,
        },
    )
    try:
        configured.services["ys"].search = AsyncMock(return_value=_wiki_page())
        configured.context = SimpleNamespace(
            get_current_chat_provider_id=AsyncMock(return_value="p"),
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(completion_text="需要劫波莲。")
            ),
        )
        event = Event("ys 纳西妲 突破")
        asyncio.run(_collect(configured.wiki_command_ys(event)))
        assert len(event.sent) == 1 and "正在查询" not in event.sent[0]
    finally:
        asyncio.run(configured.terminate())


def test_query_notice_is_skipped_for_help(plugin):
    instance, Event, _ = plugin
    configured = type(instance)(object(), {"games": ["ys"]})
    try:
        event = Event("wikihelp")
        asyncio.run(_collect(configured.wiki_command_help(event)))
        assert len(event.sent) == 1 and "游戏指令：" in event.sent[0]
    finally:
        asyncio.run(configured.terminate())


def test_wiki_compare_tool_only_supports_sts2(plugin):
    instance, Event, module = plugin
    instance.services["sts2"] = SimpleNamespace(
        profile=module.PROFILES["sts2"],
        compare=AsyncMock(return_value={"status": "compare", "game": "sts2"}),
    )
    ok = json.loads(
        asyncio.run(instance.wiki_compare(Event(), "燃烧之血", "红头骨", "", "sts2"))
    )
    assert ok["status"] == "compare"
    unsupported = json.loads(
        asyncio.run(instance.wiki_compare(Event(), "草神", "钟离", "", "ys"))
    )
    assert unsupported["code"] == "unsupported"


def test_sts2_image_send_requests_webp_conversion(plugin):
    import contextlib

    instance, Event, module = plugin
    seen = {}

    @contextlib.asynccontextmanager
    async def fake_image(url, cache=None, **kwargs):
        seen.update(kwargs)
        yield "/tmp/sts2-image.jpg"

    event = Event("")
    event.image_result = lambda path: ("image", path)
    with patch.object(module, "prepared_image", fake_image):
        asyncio.run(
            instance._send_entry_image(
                event,
                "https://cdn.spire-codex.com/cards-full/stable/test.webp",
                convert_webp=True,
            )
        )
    assert seen.get("convert_webp") is True


@pytest.mark.parametrize("game", list(PROFILES))
@pytest.mark.parametrize("tail", ["", " help"])
def test_game_help_redirects_without_search_or_model(plugin, game, tail):
    instance, Event, _ = plugin
    for service in instance.services.values():
        service.search = AsyncMock(side_effect=AssertionError("help must not search"))
    event = Event(f"{PROFILES[game].command}{tail}")
    handler = getattr(instance, f"wiki_command_{game}")
    assert asyncio.run(_collect(handler(event))) == []
    assert event.sent == ["查看统一帮助：/wikihelp"]
    for service in instance.services.values():
        service.search.assert_not_awaited()


def test_unified_help_lists_enabled_games_and_shared_actions(plugin):
    instance, Event, _ = plugin
    event = Event("wikihelp")
    assert asyncio.run(_collect(instance.wiki_command_help(event))) == []
    assert len(event.sent) == 1
    text = event.sent[0]
    for code, profile in PROFILES.items():
        assert (f"/{profile.command} {profile.name}" in text) == (
            code in instance.services
        )
    assert text.count("/wikiop stats：") == 1
    assert "session on|off" in text and "session status|reset" in text


def test_unified_help_rejects_unknown_arguments_and_respects_whitelist(plugin):
    instance, Event, _ = plugin
    event = Event("wikihelp stats", admin=True)
    assert asyncio.run(_collect(instance.wiki_command_help(event))) == []
    assert event.sent == ["用法：/wikihelp"]
    instance.sessions = {"another-session"}
    denied = asyncio.run(_collect(instance.wiki_command_help(Event("wikihelp"))))
    assert len(denied) == 1 and "当前会话未启用" in denied[0]


@pytest.mark.parametrize("game", list(PROFILES))
@pytest.mark.parametrize("action", ["stats", "clear-cache", "doctor", "session off"])
def test_game_admin_parameters_only_redirect_to_op(plugin, game, action):
    instance, Event, _ = plugin
    instance._admin_action = AsyncMock(side_effect=AssertionError("old admin entry"))
    event = Event(f"{PROFILES[game].command} {action}", admin=True)
    handler = getattr(instance, f"wiki_command_{game}")
    assert asyncio.run(_collect(handler(event))) == []
    assert event.sent == [f"管理指令请使用：/wikiop {action}"]
    instance._admin_action.assert_not_called()


@pytest.mark.parametrize(
    "tail", ["", "unknown", "stats extra", "clear-cache extra", "doctor extra"]
)
def test_op_invalid_arguments_do_not_execute_actions(plugin, tail):
    instance, Event, _ = plugin
    instance._admin_action = AsyncMock(side_effect=AssertionError("unexpected action"))
    replies = asyncio.run(
        _collect(instance.wiki_command_op(Event(f"wikiop {tail}", admin=True)))
    )
    assert len(replies) == 1 and replies[0].startswith("用法：/wikiop")
    instance._admin_action.assert_not_called()


@pytest.mark.parametrize(
    "tail", ["", "stats", "clear-cache", "doctor", "session on", "unknown"]
)
def test_op_rejects_non_admin_before_dispatch(plugin, tail):
    instance, Event, _ = plugin
    instance._admin_action = AsyncMock(side_effect=AssertionError("unexpected action"))
    replies = asyncio.run(_collect(instance.wiki_command_op(Event(f"wikiop {tail}"))))
    assert len(replies) == 1 and "仅限 AstrBot 管理员" in replies[0]
    instance._admin_action.assert_not_called()


@pytest.mark.parametrize("name", ["wikihelp", "wiki_help", "WIKIHELP", "WIKI_HELP"])
def test_help_alias_registration_and_permissions(plugin, name):
    instance, Event, _ = plugin
    handler = instance.wiki_command_help
    assert name in {handler.command_name, *handler.command_aliases}
    event = Event(f"/{name}")
    assert asyncio.run(_collect(handler(event))) == []
    assert event.sent == [instance._help_text()]
    instance.sessions = {"other-session"}
    denied = asyncio.run(_collect(handler(Event(f"/{name}"))))
    assert len(denied) == 1 and "当前会话未启用" in denied[0]


@pytest.mark.parametrize("name", ["wikiop", "wiki_op", "WIKIOP", "WIKI_OP"])
def test_op_alias_registration_accepts_uppercase_actions_and_checks_admin(plugin, name):
    instance, Event, _ = plugin
    handler = instance.wiki_command_op
    registered = {handler.command_name, *handler.command_aliases}
    assert name in registered
    assert "op" not in {item.casefold() for item in registered}
    instance.cache.clear = AsyncMock(return_value=0)
    for service in instance.services.values():
        service.clear_parse_cache = AsyncMock(return_value=0)
    denied = asyncio.run(_collect(handler(Event(f"/{name} CLEAR-CACHE"))))
    assert len(denied) == 1 and "管理员" in denied[0]
    instance.cache.clear.assert_not_awaited()
    replies = asyncio.run(_collect(handler(Event(f"/{name} CLEAR-CACHE", admin=True))))
    assert len(replies) == 1 and "已清理缓存" in replies[0]
    instance.cache.clear.assert_awaited_once()
    event = Event(f"/{name} SESSION OFF", admin=True)
    assert asyncio.run(_collect(handler(event))) == []
    assert instance.session_overrides[event.unified_msg_origin] is False
    event = Event(f"/{name} SESSION ON", admin=True)
    assert asyncio.run(_collect(handler(event))) == []
    assert instance.session_overrides[event.unified_msg_origin] is True


def test_uppercase_admin_action_with_extra_argument_does_not_clear_cache(plugin):
    instance, Event, _ = plugin
    instance.cache.clear = AsyncMock()
    replies = asyncio.run(
        _collect(
            instance.wiki_command_op(Event("/WIKIOP CLEAR-CACHE extra", admin=True))
        )
    )
    assert replies == ["用法：/wikiop clear-cache"]
    instance.cache.clear.assert_not_awaited()


def test_disabled_images_keep_material_details_in_the_overview_prompt(plugin):
    instance, Event, _ = plugin
    instance.image_reply = False
    page = _wiki_page()
    page["evidence"][0]["text"] = "劫波莲 × 168；摩拉 × 420000"
    instance.services["ys"].search = AsyncMock(return_value=page)
    generate = AsyncMock(
        return_value=SimpleNamespace(completion_text="需要劫波莲168株。")
    )
    instance.context = SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="p"),
        llm_generate=generate,
    )
    event = Event("ys 纳西妲 突破材料")
    asyncio.run(_collect(instance.wiki_command_ys(event)))
    prompt = generate.await_args.kwargs["prompt"]
    assert "保留数量、单位、等级和条件" in prompt
    assert "细节已由随回复的证据卡片展示" not in prompt
    assert len(event.sent) == 1 and "168" in event.sent[0]


@pytest.mark.parametrize("failure", ["no_font", "render", "send"])
def test_failed_cards_deliver_material_details_as_text(plugin, failure):
    instance, Event, module = plugin
    page = _wiki_page()
    page["evidence"][0]["text"] = "劫波莲 × 168；摩拉 × 420000"
    instance.services["ys"].search = AsyncMock(return_value=page)
    instance.context = SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="p"),
        llm_generate=AsyncMock(
            return_value=SimpleNamespace(completion_text="需要准备当地特产。")
        ),
    )
    event = Event("ys 纳西妲 突破材料")
    event.image_result = lambda path: ("image", path)
    send_text = event.send

    async def send(result):
        if isinstance(result, tuple):
            raise RuntimeError("upload failed")
        await send_text(result)

    if failure == "send":
        event.send = send
    renderer = (
        {"side_effect": RuntimeError("render failed")}
        if failure == "render"
        else {"return_value": None if failure == "no_font" else b"png"}
    )
    with patch.object(module, "render_card", **renderer):
        asyncio.run(_collect(instance.wiki_command_ys(event)))
    assert len(event.sent) == 2
    assert "原文摘录" in event.sent[1]
    assert "劫波莲" in event.sent[1] and "168" in event.sent[1]


def test_default_all_games_doctor_is_complete_and_local(tmp_path):
    module, Event = _install_stubs(str(tmp_path))
    instance = module.GameWiki(object(), {})
    instance.context = SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="test"),
        llm_generate=AsyncMock(side_effect=AssertionError("model must not run")),
    )

    async def run():
        try:
            with patch(
                "httpx.AsyncClient.send",
                AsyncMock(side_effect=AssertionError("doctor must not request HTTP")),
            ):
                event = Event("wikiop doctor", admin=True)
                await _collect(instance.wiki_command_op(event))
                assert len(event.sent) == 1
                assert set(instance.services) == set(PROFILES)
                assert instance.sts2_chinese_sources
                for client in instance.clients:
                    assert f"[{client.game}/{client.source}]" in event.sent[0]
                    assert set(client.health()) == {
                        "blocked_seconds",
                        "pending",
                        "closed",
                    }
                    assert isinstance(client.stats()["errors"], dict)
                instance.context.llm_generate.assert_not_awaited()
        finally:
            await instance.terminate()
        assert all(client.health()["closed"] for client in instance.clients)

    asyncio.run(run())


def test_voice_followup_candidate_confirmation_and_model_tool_read(plugin):
    from test_query import VoiceClient

    instance, Event, module = plugin
    client = VoiceClient()
    service = module.QueryService(client, profile=module.PROFILES["ys"])
    instance.services["ys"] = service
    instance.image_reply = False
    instance.context = SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value="test"),
        llm_generate=AsyncMock(side_effect=RuntimeError("use local evidence")),
    )

    async def run():
        first = Event("ys 胡桃")
        await _collect(instance.wiki_command_ys(first))
        follow = Event("语音")
        await instance.wiki_followup(follow)
        assert follow.stopped and "测试语音证据" in str(follow.sent)
        assert "胡桃/语音" in str(follow.sent)

        # The original aspect question survives disambiguation and selection.
        request = client.request

        async def fuzzy(params, ttl):
            if params["action"] == "query":
                return {
                    "query": {
                        "search": [
                            {"title": "胡桃", "pageid": 1},
                            {"title": "桃子", "pageid": 3},
                        ]
                    }
                }
            return await request(params, ttl)

        client.request = fuzzy
        choice_event = Event("ys 桃桃 语音", origin="other:GroupMessage:2")
        await _collect(instance.wiki_command_ys(choice_event))
        assert "1." in str(choice_event.sent)
        selected = Event("1", origin=choice_event.unified_msg_origin)
        await instance.wiki_followup(selected)
        assert "测试语音证据" in str(selected.sent)

        tool = json.loads(
            await instance.wiki_read(Event(), 1, "", "语音", "ys", "bwiki")
        )
        assert tool["title"] == "胡桃/语音"
        assert "测试语音证据" in str(tool["evidence"])

    asyncio.run(run())


def test_entry_image_owns_downloaded_file_until_send_finishes(plugin, tmp_path):
    import io
    from PIL import Image

    instance, Event, module = plugin
    source = io.BytesIO()
    Image.new("RGB", (2, 2), "white").save(source, format="PNG")
    body = source.getvalue()
    image_module = sys.modules[module.prepared_image.__module__]
    url = "https://cdn.spire-codex.com/owned.png"

    async def run():
        event = Event()
        owned = tmp_path / "upstream-owned.png"
        owned.write_bytes(body)
        event.image_result = lambda value: value
        await instance._send_entry_image(event, str(owned))
        assert not event.sent and not instance._recent_images
        paths = []

        async def send(path):
            assert path != str(owned) and path != url
            assert Path(path).read_bytes() == body
            await asyncio.sleep(0)
            assert Path(path).exists()
            paths.append(path)

        event.send = send
        with patch.object(
            image_module, "_download", AsyncMock(return_value=body)
        ) as download:
            await instance._send_entry_image(event, url)
            assert len(paths) == 1 and not Path(paths[0]).exists()
            await instance._send_entry_image(event, url)
            download.assert_awaited_once_with(url)
            assert len(paths) == 1

    asyncio.run(run())
