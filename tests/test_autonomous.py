"""聊天状态照：模拟真实回复、平台回执、原消息查询和绘图，禁止实际付费调用。"""

import asyncio
import json
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from gemini_drawer.commands.actions import SelfieGenerateAction
from gemini_drawer.config import AutonomousConfig
from gemini_drawer.core.autonomous import AutonomousQuota, status_selfie_scene
from gemini_drawer.plugin import GeminiDrawerPlugin
from test_selfie_failover import REFERENCE_B64, configure, success_response
from test_selfie_failover import runtime  # noqa: F401

REPLY = "哈哈，我还在窗边给薄荷浇水呢"
SOURCE = "现在忙什么呢？"


def message(user_id="42", text=SOURCE, group_id="", **extra):
    return {
        "session_id": "stream-1",
        "message_id": "target",
        "message_info": {
            "user_info": {"user_id": user_id},
            "group_info": {"group_id": group_id} if group_id else None,
        },
        "raw_message": [{"type": "text", "data": text}],
        **extra,
    }


async def mark(plugin, reply=REPLY, target="target"):
    result = await plugin.mark_chat_reply(session_id="stream-1", reply_message_id=target, response=reply)
    assert result == {"action": "continue"}


async def receipt(plugin, group_id="", sent=True, **extra):
    delivered = message("bot", "哈哈", group_id, message_id="outbound", reply_to="target")
    delivered.update(extra)
    await plugin.handle_autonomous_draw(message=delivered, sent=sent, set_reply=False)


async def chat(plugin, group_id=""):
    await mark(plugin)
    await receipt(plugin, group_id)
    await asyncio.gather(*plugin._background_tasks)


def setup_chat(plugin, tmp_path, monkeypatch):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "selfie_base.jpg").write_bytes(b"fixture-reference")
    monkeypatch.setattr("gemini_drawer.plugin.__file__", str(tmp_path / "plugin.py"))
    plugin.set_plugin_config({
        "plugin": {"config_version": "1.17.1"},
        "autonomous": {"enabled": True},
        "selfie": {"enable": True},
    })
    plugin._autonomous_quota = AutonomousQuota(tmp_path / "quota.json")
    plugin.ctx.message = SimpleNamespace(get_by_id=AsyncMock(return_value=message()))
    monkeypatch.setattr("gemini_drawer.plugin.random.random", Mock(return_value=0.0))


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    plugin = GeminiDrawerPlugin()
    plugin._ctx = SimpleNamespace(logger=logging.getLogger("test.autonomous"))
    setup_chat(plugin, tmp_path, monkeypatch)
    plugin._run_media_tool = AsyncMock(return_value={"success": True})
    return plugin


def test_autonomous_uses_delivery_hook_instead_of_planner_tool(plugin):
    components = [c for c in plugin.get_components() if c["name"] == "gemini_autonomous_draw"]
    assert len(components) == 1
    assert components[0]["type"] == "HOOK_HANDLER"
    assert components[0]["metadata"]["hook"] == "send_service.after_send"
    assert components[0]["metadata"]["mode"] == "observe"


@pytest.mark.parametrize("field", ["private_probability", "group_probability"])
@pytest.mark.parametrize("value", [-0.01, 1.01, float("nan")])
def test_probability_bounds(field, value):
    with pytest.raises(ValidationError):
        AutonomousConfig(**{field: value})


@pytest.mark.parametrize("group_id,roll,hit", [
    ("", 0.149, True), ("", 0.15, False), ("123", 0.019, True), ("123", 0.02, False),
    ("123", 0.1, False), ("", 0.1, True),
])
async def test_per_chat_probability_and_identity(plugin, monkeypatch, group_id, roll, hit):
    monkeypatch.setattr("gemini_drawer.plugin.random.random", lambda: roll)
    plugin.ctx.message.get_by_id.return_value = message(group_id=group_id)
    await chat(plugin, group_id)
    if not hit:
        plugin.ctx.message.get_by_id.assert_not_awaited()
        plugin._run_media_tool.assert_not_awaited()
        assert not plugin._autonomous_quota.rows
        return
    plugin.ctx.message.get_by_id.assert_awaited_once_with("target", stream_id="stream-1", include_binary_data=False)
    args, kwargs = plugin._run_media_tool.await_args
    assert args[:4] == ("gemini_autonomous_draw", SelfieGenerateAction, "stream-1", "selfie")
    assert args[4]["single_image_only"] and args[4]["autonomous_reply"] == REPLY
    assert "笑弯" in args[4]["requested_action"] and SOURCE not in str(args)
    assert kwargs == {"user_id": "42", "group_id": group_id}
    assert json.loads(plugin._autonomous_quota.path.read_text())["streams"]["stream-1"]["count"] == 1


@pytest.mark.parametrize("group_id,hit", [("", True), ("123", False)])
async def test_converted_voice_uses_marked_text_and_rolls_once(plugin, monkeypatch, caplog, group_id, hit):
    roll = Mock(return_value=0.1)
    monkeypatch.setattr("gemini_drawer.plugin.random.random", roll)
    plugin.ctx.message.get_by_id.return_value = message(group_id=group_id)
    info = message("bot", group_id=group_id)["message_info"]
    info["additional_config"] = {"tts_normal_reply": True, "tts_proactive_voice": True}
    voice = [{"type": "voice", "data": "[语音: 占位]", "binary_data_base64": "audio-data"}]
    await mark(plugin)
    with caplog.at_level(logging.INFO):
        await receipt(plugin, message_info=info, raw_message=voice)
        await receipt(plugin, group_id)
        await asyncio.gather(*plugin._background_tasks)
    roll.assert_called_once()
    assert "语音回复" in caplog.text and REPLY not in caplog.text
    if hit:
        plugin._run_media_tool.assert_awaited_once()
        assert plugin._run_media_tool.await_args.args[4]["autonomous_reply"] == REPLY
        assert "audio-data" not in str(plugin._run_media_tool.await_args)
    else:
        plugin.ctx.message.get_by_id.assert_not_awaited()


@pytest.mark.parametrize("case", ["failed", "unmarked", "manual", "mixed", "no_chat"])
async def test_unrelated_voice_cannot_trigger(plugin, case):
    info = message("bot")["message_info"]
    info["additional_config"] = {"tts_normal_reply": case != "manual", "tts_proactive_voice": case != "unmarked"}
    segments = [{"type": "voice", "data": "audio"}]
    if case == "mixed":
        segments.append({"type": "image", "data": "image"})
    if case != "no_chat":
        await mark(plugin)
    await receipt(plugin, sent=case != "failed", message_info=info, raw_message=segments)
    assert not plugin._background_tasks
    assert not plugin._autonomous_quota.rows


async def test_split_reply_rolls_once_even_on_miss(plugin, monkeypatch):
    roll = Mock(side_effect=[0.9, 0.0])
    monkeypatch.setattr("gemini_drawer.plugin.random.random", roll)
    await mark(plugin)
    await receipt(plugin)
    await receipt(plugin, message_id="second")
    roll.assert_called_once()
    assert not plugin._background_tasks


@pytest.mark.parametrize("case", [
    "no_reply", "unanchored", "failed", "expired", "wrong_session", "wrong_target",
    "image", "voice", "empty", "already_discussing_photo", "disabled", "general", "plugin",
    "selfie_off", "quota_uninitialized", "daily_limit", "global_daily_limit", "private_off",
    "group_off", "pending", "recent_media",
])
async def test_skips_without_even_loading_chat(plugin, case):
    extra = {}
    if case == "disabled":
        plugin.config.autonomous.enabled = False
    elif case == "general":
        plugin.config.general.enable_gemini_drawer = False
    elif case == "plugin":
        plugin.config.plugin.enabled = False
    elif case == "selfie_off":
        plugin.config.selfie.enable = False
    elif case == "pending":
        plugin._begin_media_task("stream-1")
    elif case == "recent_media":
        plugin._mark_media_sent("stream-1")
    elif case == "quota_uninitialized":
        plugin._autonomous_quota = None
    elif case in {"daily_limit", "global_daily_limit"}:
        setattr(plugin.config.autonomous, case, 0)
    elif case in {"private_off", "group_off"}:
        setattr(plugin.config.autonomous, case.split("_")[0] + "_probability", 0)
    elif case == "wrong_session":
        extra["session_id"] = "other"
    elif case == "wrong_target":
        extra["reply_to"] = "other"
    elif case in {"image", "voice", "empty"}:
        extra["raw_message"] = [] if case == "empty" else [{"type": case, "data": "media"}]

    if case != "no_reply":
        await mark(plugin, "自拍发啦" if case == "already_discussing_photo" else REPLY,
                   target="" if case == "unanchored" else "target")
    if case == "expired":
        plugin._chat_replies["stream-1", "target"] = (-1000, REPLY)
    await receipt(plugin, group_id="123" if case == "group_off" else "", sent=case != "failed", **extra)
    assert not plugin._background_tasks
    plugin._run_media_tool.assert_not_awaited()
    if plugin._autonomous_quota:
        assert not plugin._autonomous_quota.rows


@pytest.mark.parametrize("source", [
    None, {"success": False}, message("bot"), message(""), message(is_command=True),
    message(is_notify=True), message(group_id="123"), message(session_id="alien"),
    message(message_id="alien"), message(text="/绘图 猫"), message(text="别发图了"),
    message(text="给我发一张自拍"), message(text="刚才那张照片真好看"),
])
async def test_invalid_source_and_media_requests_do_not_spend_quota(plugin, source):
    plugin.ctx.message.get_by_id.return_value = source
    await chat(plugin)
    assert not plugin._autonomous_quota.rows
    plugin._run_media_tool.assert_not_awaited()


@pytest.mark.parametrize("case", ["admin", "blacklist", "missing_reference", "lookup_error"])
async def test_checks_before_reserving(plugin, case):
    if case == "missing_reference":
        plugin.config.selfie.reference_image_path = "absent.jpg"
    elif case == "lookup_error":
        plugin.ctx.message.get_by_id.side_effect = TimeoutError
    else:
        plugin.set_plugin_config({
            **plugin.get_plugin_config_data(),
            "general": {"admins": [99], "blacklist_groups": [123] if case == "blacklist" else []},
            "behavior": {"admin_only_mode": case == "admin"},
        })
    plugin.ctx.message.get_by_id.return_value = message(group_id="123")
    await chat(plugin, "123")
    assert not plugin._autonomous_quota.rows
    plugin._run_media_tool.assert_not_awaited()


async def test_recheck_after_await_and_before_reservation(plugin):
    async def lookup(*args, **kwargs):
        plugin._mark_media_sent("stream-1")
        return message()

    plugin.ctx.message.get_by_id.side_effect = lookup
    await chat(plugin)
    assert not plugin._autonomous_quota.rows
    plugin._run_media_tool.assert_not_awaited()


async def test_concurrent_generations_and_failure_still_spend_once(plugin):
    plugin._run_media_tool.return_value = {"success": False}
    await asyncio.gather(*(chat(plugin) for _ in range(5)))
    await chat(plugin)
    plugin._run_media_tool.assert_awaited_once()
    assert plugin._autonomous_quota.rows["stream-1"]["count"] == 1
    assert not plugin._status_photos


async def test_background_does_not_block_reply_and_unload_cancels_it(plugin):
    started = asyncio.Event()

    async def slow(*args, **kwargs):
        plugin._begin_media_task("stream-1")
        started.set()
        await asyncio.Event().wait()

    plugin._run_media_tool.side_effect = slow
    await mark(plugin)
    await receipt(plugin)
    await asyncio.wait_for(started.wait(), 2)
    task, = plugin._background_tasks
    assert not task.done()
    assert await plugin.guard_pending_media_reply(session_id="stream-1") == {"action": "continue"}
    await plugin.on_unload()
    assert task.cancelled() and not plugin._status_photos
    assert plugin._autonomous_quota.rows["stream-1"]["count"] == 1


def test_time_based_scene_only_contains_visual_cues():
    scene = status_selfie_scene("我刚醒，私密词", datetime(2026, 12, 13, 8))
    assert "冬季清晨" in scene and "眼角" in scene
    assert "私密词" not in scene and "2026" not in scene
    assert "摊开的书" in status_selfie_scene("我在看书", datetime(2026, 3, 15, 10))
    assert "夏季夜晚" in status_selfie_scene("嗯", datetime(2026, 7, 1, 21))


@pytest.mark.parametrize("case", ["polished", "unavailable", "off", "echo", "failed_send", "failed_draw"])
async def test_reply_to_image_pipeline_without_real_requests(runtime, case, monkeypatch, tmp_path):  # noqa: F811
    from gemini_drawer.core.history import history_store

    plugin = runtime.plugin
    setup_chat(plugin, tmp_path, monkeypatch)
    configure(runtime, "image", backup=False)
    config = plugin.get_plugin_config_data()
    config["selfie"]["polish_enable"] = case != "off"
    monkeypatch.setattr(plugin, "get_plugin_config_data", lambda: config)
    plugin.ctx.llm = SimpleNamespace(
        get_available_models=AsyncMock(return_value=[] if case == "unavailable" else ["replyer"]),
        generate=AsyncMock(return_value={"success": True, "response": "手持喷壶在窗边给薄荷浇水，笑着自拍"}),
    )
    plugin.ctx.message.get_by_id.return_value["raw_message"].append({"type": "image", "data": "chat-photo"})
    if case == "echo":
        plugin.ctx.llm.generate.return_value["response"] = REPLY
    if case == "failed_send":
        runtime.send.image.return_value = {"sent": False}

    async def handler(request):
        if case == "failed_draw":
            return httpx.Response(400)
        payload = success_response("image").json()
        payload["choices"] *= 2
        return httpx.Response(200, json=payload)

    runtime.handler = handler
    await chat(plugin)
    runtime.send.text.assert_not_awaited()
    if case == "failed_draw":
        runtime.send.image.assert_not_awaited()
    else:
        runtime.send.image.assert_awaited_once()
        assert runtime.send.image.await_args.args[1] == "stream-1"
        assert runtime.send.image.await_args.kwargs["sync_to_maisaka_history"]
    content = json.loads(runtime.requests[0].content)["messages"][0]["content"]
    assert [p["image_url"]["url"] for p in content if p["type"] == "image_url"] == [
        "data:image/png;base64," + REFERENCE_B64,
    ]
    assert "保持底图人物" in content[0]["text"]
    if case in {"unavailable", "off", "echo"}:
        assert "笑弯" in content[0]["text"]
    if case in {"unavailable", "off"}:
        plugin.ctx.llm.generate.assert_not_awaited()
    elif case != "echo":
        polish = plugin.ctx.llm.generate.await_args.kwargs["prompt"]
        assert REPLY in polish and SOURCE not in polish
        assert "喷壶" in content[0]["text"]
    assert all(text not in str(content) for text in (REPLY, SOURCE, "chat-photo"))
    store = history_store()
    detail = store.detail(store.list_records()["rows"][0]["id"])["payload"]
    assert detail["source"] == "gemini_autonomous_draw" and detail["reference_count"] == 1
    assert REPLY not in detail["prompt"] and SOURCE not in detail["prompt"]
    assert detail["sent_count"] == (0 if case.startswith("failed") else 1)
    assert plugin._autonomous_quota.rows["stream-1"]["count"] == 1


def timestamp(text):
    return (
        datetime.fromisoformat(text)
        .replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        .timestamp()
    )


@pytest.mark.asyncio
async def test_quota_restart_midnight_and_limits(tmp_path):
    cfg = AutonomousConfig(daily_limit=2, global_daily_limit=3)
    path = tmp_path / "quota.json"
    quota = AutonomousQuota(path)
    t = timestamp("2026-11-12T22:50:00")
    assert not await quota.reserve("s", cfg, t)
    quota = AutonomousQuota(path)
    assert "冷却" in await quota.reserve("s", cfg, t + 60)
    assert not await quota.reserve("s", cfg, t + 3600)
    assert "用完" in await quota.reserve("s", cfg, t + 3700)
    assert not await quota.reserve("other", cfg, t + 3700)
    assert "总次数" in await quota.reserve("third", cfg, t + 3700)
    midnight = timestamp("2026-11-13T00:01:00")
    assert "冷却" in await quota.reserve("s", cfg, midnight)
    assert not await quota.reserve("s", cfg, midnight + 3600)
    assert quota.rows["s"]["count"] == 1


@pytest.mark.asyncio
async def test_corrupt_and_unwritable_quota_stop_generation(tmp_path, monkeypatch):
    path = tmp_path / "quota.json"
    path.write_text("broken")
    quota = AutonomousQuota(path)
    assert await quota.reserve("s", AutonomousConfig(), 1800000000)
    path.unlink()
    quota = AutonomousQuota(path)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr("gemini_drawer.core.autonomous._atomic_write_text", fail)
    assert "保存失败" in await quota.reserve("s", AutonomousConfig(), 1800000000)
    assert quota.error and not quota.rows
