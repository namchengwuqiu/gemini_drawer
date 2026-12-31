"""各词库手动分类在列表、命令、随机抽取和刷新时保持一致。"""

import pytest

from gemini_drawer.core.gallery_import import build
from gemini_drawer.core.managers import DataManager, data_manager
from gemini_drawer.plugin import GeminiDrawerPlugin

PROMPT = "因为脸型过于相似，请更改面部信息，让各自的特征更加突出"


def refresh(kind, content=PROMPT, title="原名"):
    if kind == "prompts":
        data_manager.add_prompt(title, content)
        return title
    if kind == "gallery":
        build([("on-13578", title, "其他", "其他", content)], data_manager.data_dir)
        return "画廊on-13578"
    key = f"大香蕉/人物/{title}"
    data_manager.save_banana_data({"prompts": {
        key: {"content": content, "section_id": "section", "prompt_id": "42", "source_title": title}
    }})
    return key


@pytest.mark.parametrize("kind", ["banana", "gallery"])
async def test_manual_type_survives_refresh_and_reset(kind):
    plugin = GeminiDrawerPlugin()
    key = refresh(kind)
    flags = dict(include_banana=True, include_gallery=True, show_restricted=False)
    library = data_manager.gallery.path if kind == "gallery" else data_manager.banana_file
    before = library.read_bytes()

    async def change(row, mode):
        return await plugin.drawer_set_prompt_type(kind, row["id"], row["version"], mode)

    async def only(mode):
        result = await plugin.drawer_list(kind, prompt_type=mode)
        assert result["total"] == 1
        return result["rows"][0]

    original = await only("text")
    assert original["manual_type"] == "auto"
    assert (await change(original, "single"))["ok"]
    assert not (await change(original, "multi"))["ok"]  # 旧页面不能覆盖新分类
    assert (await plugin.drawer_list(kind, prompt_type="text"))["total"] == 0
    row = await only("single")
    assert row["automatic_refs"] == 0 and row["manual_type"] == "single"
    assert data_manager.random_preset(0, **flags) is None
    assert data_manager.random_preset(1, **flags) == (row["name"], PROMPT)
    assert data_manager.resolve_presets(key)[key][1] == 1
    assert library.read_bytes() == before

    key = refresh(kind, "根据图一和图二合影", "新名")
    reopened = DataManager(data_manager.data_file)
    row = await only("single")
    assert row["automatic_refs"] == 2
    assert reopened.resolve_presets(row["name"])[row["name"]][1] == 1
    assert reopened.random_preset(1, **flags)[0] == row["name"]
    assert (await change(row, "text"))["ok"]
    assert data_manager.random_preset(1, **flags) is None
    assert data_manager.random_preset(0, **flags)[0] == row["name"]
    assert (await change(await only("text"), "auto"))["ok"]
    assert (await only("multi"))["manual_type"] == "auto"
    assert data_manager.random_preset(0, **flags) is None
    key = refresh(kind)
    assert (await change(await only("text"), "multi"))["ok"]
    assert data_manager.random_preset(0, **flags) is None
    detail = (await plugin.drawer_detail(kind, key))["payload"]
    assert detail["minimum_reference_images"] == 2 and detail["command"].startswith("/多图+")


async def test_banana_matching_uses_section_and_id_not_title():
    plugin = GeminiDrawerPlugin()
    entries = {f"大香蕉/{section}/肖像": {"content": "画一张肖像", "source_title": "肖像",
                                     "prompt_id": "42", "section_id": section} for section in ("A", "B")}
    data_manager.save_banana_data({"prompts": entries})
    row = (await plugin.drawer_list("banana"))["rows"][1]
    assert (await plugin.drawer_set_prompt_type("banana", row["id"], row["version"], "single"))["ok"]
    entries["大香蕉/0/肖像"] = {"content": "风景", "source_title": "肖像"}
    data_manager.save_banana_data({"prompts": entries})
    assert data_manager.resolve_presets("肖像3") == {"肖像3": ("画一张肖像", 1)}
    assert data_manager.resolve_presets("肖像2") == {"肖像2": ("画一张肖像", 0)}
    assert data_manager.random_preset(1, include_banana=True, include_gallery=True,
                                      show_restricted=False) == ("肖像3", "画一张肖像")


async def test_type_change_respects_visibility_and_rejects_bad_input():
    plugin = GeminiDrawerPlugin()
    data_manager.save_banana_data({"prompts": {"旧": "星空", "限制": {"restricted": True, "content": "星空"}}})
    for row in (await plugin.drawer_list("banana"))["rows"]:
        key, version = row["id"], row["version"]
        assert not (await plugin.drawer_set_prompt_type("channels", key, version, "text"))["ok"]
        assert not (await plugin.drawer_set_prompt_type("banana", key, version, "invalid"))["ok"]
        if key == "旧":
            assert (await plugin.drawer_set_prompt_enabled("banana", key, version, False))["ok"]
        assert (await plugin.drawer_set_prompt_type("banana", key, version, "single"))["ok"]
        assert not data_manager.resolve_presets(key)
    assert data_manager.random_preset(1, include_banana=True, include_gallery=True, show_restricted=False) is None
    assert data_manager.resolve_presets("限制", show_restricted=True)["限制"][1] == 1


@pytest.mark.parametrize("kind", ["prompts", "banana", "gallery"])
async def test_named_draw_uses_saved_classification(kind, monkeypatch):
    from unittest.mock import AsyncMock
    from gemini_drawer.commands.base_commands import BaseDrawCommand
    from gemini_drawer.commands.draw_commands import UniversalPromptCommand, MultiImageDrawCommand, TextPresetDrawCommand
    from gemini_drawer.plugin import CompatMessage

    plugin = GeminiDrawerPlugin()
    refresh(kind)
    monkeypatch.setattr(BaseDrawCommand, "execute", AsyncMock(return_value=(True, "ok", True)))

    def command(cls, text):
        cmd = cls(message=CompatMessage({"raw_message": [{"type": "text", "data": text}]}), plugin_config={})
        cmd.send_text = AsyncMock()
        return cmd

    for mode in ("single", "text", "multi"):
        row, = (await plugin.drawer_list(kind))["rows"]
        changed = await plugin.drawer_set_prompt_type(kind, row["id"], row["version"], mode)
        assert changed["ok"]
        normal = command(UniversalPromptCommand, "/+" + row["name"])
        multi = command(MultiImageDrawCommand, "/多图+" + row["name"])
        detail = (await plugin.drawer_detail(kind, row["id"]))["payload"]
        prefix = {"text": "/文生图+", "single": "/+", "multi": "/多图+"}[mode]
        assert detail["command"] == prefix + row["name"]
        text = command(TextPresetDrawCommand, "/文生图+" + row["name"])
        if mode == "text":
            assert await text.get_prompt() == PROMPT
        else:
            assert await text.get_prompt() is None
            assert detail["command"] in text.send_text.await_args.args[0]
        result = await normal.execute()
        if mode == "multi":
            assert result[1] == "需要多图"
            assert await multi.get_prompt() == PROMPT
        else:
            assert result[1] == "ok"
            assert normal.allow_text_only == (mode == "text")
            assert await multi.get_prompt() is None
