"""主动识图只提示本轮相关图片，不代替 Planner 作答。"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from gemini_drawer.core.persona_hint import SELF_IMAGE_TOOL, AppearanceMemory, Candidate, find_candidate
from gemini_drawer.core.persona_match import PersonaMatcher, read_reference
from gemini_drawer.plugin import GeminiDrawerPlugin


def message(mid="pic", text="", image=False, attrs=""):
    parts = [{"type": "text", "text": f'<message msg_id="{mid}" {attrs}>\n{text}'}]
    if image:
        parts.append({"type": "image", "image_base64": "omitted", "image_format": "png"})
    return {"item_type": "UserMessageItem", "parts": parts}


def call(tool):
    return {"item_type": "FunctionCallItem", "tool_call": {"func_name": tool}}


PIC = message(image=True)
ASK = message("ask", "抓到一只小麦")
QUOTE = message("ask", "这是不是你", attrs='quote="pic"')
END = {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "请决定下一步"}]}


@pytest.mark.parametrize(
    "items, expected",
    [
        ([PIC], Candidate("pic", "pic", False)),
        ([message("-1", "麦麦好可爱", True)], Candidate("-1", "-1", True)),
        ([PIC, ASK], Candidate("ask", "pic", True)),
        ([PIC, call("wait"), ASK], Candidate("ask", "pic", True)),
        ([PIC, call("reply"), QUOTE], Candidate("ask", "pic", True)),
        ([QUOTE], Candidate("ask", "ask", True)),
        ([message("pic", "纯文字"), QUOTE], None),
        ([ASK], None),
        ([PIC, call(SELF_IMAGE_TOOL)], None),
        ([PIC, call("reply")], None),
        ([PIC, call("wait")], None),
        ([message(image=True, attrs='user="麦麦"')], None),
        ([message(image=True, attrs='is_self_message="true"')], None),
        ([message(image=True, attrs='session_id="other"')], None),
        ([message("bad id", image=True)], None),
        (
            [
                PIC,
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<plugin_proactive_task />"}]},
            ],
            None,
        ),
    ],
)
def test_find_candidate(items, expected):
    assert find_candidate([*items, END], "session", ("麦麦", "小麦")) == expected


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    p = GeminiDrawerPlugin()
    p.set_plugin_config(
        {"plugin": {"config_version": "1.18.1"}, "selfie": {"enable": True}, "general": {"blacklist_groups": [77]}}
    )
    path = tmp_path / "base.png"
    Image.new("RGB", (8, 8), "red").save(path)
    monkeypatch.setattr(p, "_reference_path", lambda: path)
    p._ctx = SimpleNamespace(
        llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": '{"发色":"粉色"}'})),
        config=SimpleNamespace(get=AsyncMock(side_effect=["麦麦", ["小麦"]])),
        message=SimpleNamespace(get_by_id=AsyncMock(return_value={"session_id": "session", "message_info": {}})),
        logger=logging.getLogger(__name__),
    )
    return p


def request(tool=SELF_IMAGE_TOOL):
    return dict(session_id="session", items=[PIC, END], tool_definitions=[{"function": {"name": tool}}])


async def test_hint_and_refresh(plugin):
    await plugin._prepare_appearance()
    assert plugin._bot_names == ("麦麦", "小麦")
    args = request()
    result = await plugin.hint_identify_self(**args)
    items = result["modified_kwargs"]["items"]
    assert len(END["parts"]) == 1
    hint = items[-1]["parts"][-1]["text"]
    assert 'message_id="pic"' in hint and "粉色" in hint and SELF_IMAGE_TOOL in hint
    assert "tool_search" not in hint
    assert await plugin.hint_identify_self(**args) == {"action": "continue"}
    plugin.ctx.message.get_by_id.assert_awaited_once_with("pic", stream_id="session", include_binary_data=False)
    Image.new("RGB", (8, 8), "blue").save(plugin._reference_path())
    args["items"] = [message("pic2", image=True), END]
    result = await plugin.hint_identify_self(**args)
    assert "粉色" not in result["modified_kwargs"]["items"][-1]["parts"][-1]["text"]
    await asyncio.gather(*plugin._background_tasks)
    assert plugin.ctx.llm.generate.await_count == 2


async def test_deferred_tool(plugin):
    await plugin._prepare_appearance()
    args = request("tool_search")
    assert await plugin.hint_identify_self(**args) == {"action": "continue"}
    args["items"].insert(
        0, {"item_type": "SystemMessageItem", "parts": [{"type": "text", "text": SELF_IMAGE_TOOL}]}
    )
    result = await plugin.hint_identify_self(**args)
    assert "tool_search" in result["modified_kwargs"]["items"][-1]["parts"][-1]["text"]


async def test_no_hint_outside_access(plugin):
    plugin.ctx.message.get_by_id.return_value["message_info"] = {"group_info": {"group_id": "77"}}
    assert await plugin.hint_identify_self(**request()) == {"action": "continue"}
    plugin.ctx.llm.generate.assert_not_called()
    plugin.config.selfie.enable = False
    assert await plugin.hint_identify_self(**request()) == {"action": "continue"}
    assert plugin.ctx.message.get_by_id.await_count == 1


async def test_appearance_disk_cache_and_backoff(plugin, tmp_path):
    digest, data = read_reference(plugin._reference_path())
    llm = plugin.ctx.llm
    args = (digest, data, tmp_path / "traits.json", llm, plugin.ctx.logger)
    m = AppearanceMemory()
    llm.generate.return_value = {"success": False}
    await m.refresh(*args)
    await m.refresh(*args)
    assert llm.generate.await_count == 1 and not m.text
    llm.generate.return_value = {
        "success": True,
        "response": '```json\n{"发色":"粉色","发型":"短卷发，斜刘海","固定配饰":"<invalid>"}\n```',
    }
    await AppearanceMemory().refresh(*args)
    cached = AppearanceMemory()
    await cached.refresh(*args)
    assert cached.text == "发色粉色，发型短卷发，斜刘海"
    assert llm.generate.await_count == 2


async def test_verdict_cache_is_keyed_by_both_images_and_model(monkeypatch, tmp_path):
    path = tmp_path / "base"
    path.write_bytes(b"first")
    matcher = PersonaMatcher()

    async def compare(*args):
        await asyncio.sleep(0)
        return "different"

    api = AsyncMock(side_effect=compare)
    monkeypatch.setattr("gemini_drawer.core.persona_match._request_verdict", api)
    args = path, b"pic", "model", None
    results = await asyncio.gather(matcher.match(*args), matcher.match(*args))
    api.assert_awaited_once()
    assert sorted(results) == [
        ("different", False),
        ("different", True),
    ]
    await matcher.match(path, b"pic2", "model", None)
    await matcher.match(path, b"pic", "model2", None)
    path.write_bytes(b"second")
    await matcher.match(*args)
    assert api.await_count == 4
    api.side_effect = [TimeoutError, "match"]
    with pytest.raises(TimeoutError):
        await matcher.match(path, b"new", "model", None)
    assert await matcher.match(path, b"new", "model", None) == ("match", False)
