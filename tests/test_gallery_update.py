"""画廊后台更新、版本检查和失败保护。"""

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from gemini_drawer import plugin as plugin_module
from gemini_drawer.core.gallery_import import build
from gemini_drawer.core.managers import data_manager
from gemini_drawer.plugin import GeminiDrawerPlugin


@pytest.fixture
def gallery_plugin():
    plugin = GeminiDrawerPlugin()
    plugin._ctx = SimpleNamespace(logger=logging.getLogger("test"))
    plugin.set_plugin_config({})
    build([("01", "原有", "风景", "山", "白雪")], data_manager.data_dir)
    return plugin


@pytest.fixture
def server(monkeypatch):
    manifest = (
        '})({"c":["风景"],"s":["山"],"r":[["01","日出",0,0,0,0,0,0,4]]});'
        'window.PG_OPENNANA={"total":2,"v":"ext"};'
        'window.PG_PROMPT_SHARDS=[{"slug":"land-1","count":2}];'
        'window.PG_PROMPTS_VER="ver";'
    )
    files = {
        "works.js": manifest,
        "works-opennana.json": json.dumps({"c": ["人物"], "s": ["肖像"],
                                          "r": [["2", 1, "图", 0, 0, 0, 0, 0, 0, 0, 0, 3]]}),
        "land-1.json": json.dumps({"01": "山间🌄", "on-2": "参考图"}),
    }
    requests = []

    def send(request):
        name = request.url.path.split("/")[-1]
        requests.append(name)
        if name != "works.js":
            assert request.url.params["v"] == ("ver" if name == "land-1.json" else "ext")
        return httpx.Response(200, text=files[name]) if name in files else httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(send), **kw))
    return files, requests


async def test_gallery_download_once_and_preserve_disabled(gallery_plugin, server):
    plugin = gallery_plugin
    _, requests = server
    data_manager.data["disabled_gallery"] = {"画廊01": True}
    data_manager.save_data()
    before = data_manager.data_file.read_bytes()
    job = await plugin.drawer_update_gallery()
    assert job["status"] == "running"
    assert (await plugin.drawer_update_gallery())["job_id"] == job["job_id"]
    await plugin._gallery_update_task
    assert (await plugin.drawer_gallery_update_status(job["job_id"]))["status"] == "success"
    assert data_manager.gallery.count() == 2
    assert data_manager.gallery.get("画廊01")["content"] == "山间🌄"
    assert data_manager.get_prompt_matches("画廊01") == {}
    assert data_manager.get_prompt_matches("画廊on-2") == {"画廊on-2": "参考图"}
    assert data_manager.data_file.read_bytes() == before
    assert (await plugin.drawer_list("gallery"))["gallery"]["synced_at"]
    assert len(requests) == 3
    requests.clear()
    await plugin.drawer_update_gallery()
    await plugin._gallery_update_task
    assert not (await plugin.drawer_gallery_update_status(job["job_id"]))["ok"]
    assert "最新" in (await plugin.drawer_gallery_update_status())["message"]
    assert requests == ["works.js"]


@pytest.mark.parametrize("bad", [None, "{", '{"01":"山","on-2":"参考图"}'])
async def test_gallery_failure_preserves_snapshot(gallery_plugin, server, bad):
    files, _ = server
    if bad is None:
        del files["land-1.json"]
    else:
        files["land-1.json"] = bad
    old = data_manager.gallery.path.read_bytes()
    await gallery_plugin.drawer_update_gallery()
    await gallery_plugin._gallery_update_task
    assert (await gallery_plugin.drawer_gallery_update_status())["status"] == "error"
    assert data_manager.gallery.path.read_bytes() == old


async def test_gallery_unload_cancels_update(gallery_plugin, monkeypatch):
    async def slow_update(gallery, proxy, progress):
        progress("正在下载分片")
        await asyncio.Event().wait()

    monkeypatch.setattr(plugin_module, "update_gallery", slow_update)
    await gallery_plugin.drawer_update_gallery()
    await asyncio.sleep(0)
    assert (await gallery_plugin.drawer_gallery_update_status())["message"] == "正在下载分片"
    await gallery_plugin.on_unload()
    assert gallery_plugin._gallery_update_task.cancelled()
    assert data_manager.gallery.get("画廊01")["content"] == "白雪"


async def test_filter_gallery_and_disable_for_random_and_direct_use(gallery_plugin):
    plugin = gallery_plugin
    records = [(str(i), "日出", "自然", "山", f"日出 {i}") for i in range(24)]
    records += [
        ("a", "单图", "人像", "肖像", "用参考图绘制日出"),
        ("b", "合影", "人像", "肖像", "合并两张参考图"),
        ("c", "合影", "人像", "肖像", "合并三张参考图"),
    ]
    build(records, data_manager.data_dir)
    result = await plugin.drawer_list("gallery", search="日出", page=2, prompt_type="text")
    assert result["total"] == 24 and len(result["rows"]) == 4
    assert (await plugin.drawer_list("gallery", prompt_type="multi"))["total"] == 2
    assert (await plugin.drawer_list("gallery", prompt_type="multi", search="日出"))["total"] == 0
    assert not (await plugin.drawer_list("gallery", prompt_type="bad"))["ok"]
    row, = (await plugin.drawer_list("gallery", prompt_type="single"))["rows"]
    flags = dict(include_banana=False, include_gallery=True, show_restricted=False)
    assert data_manager.random_preset(1, **flags) == ("画廊a", "用参考图绘制日出")
    toggle = dict(kind="gallery", record_id=row["id"], version=row["version"])
    assert (await plugin.drawer_set_prompt_enabled(**toggle, enabled=False))["ok"]
    build(records, data_manager.data_dir)
    disabled = await plugin.drawer_list("gallery", prompt_type="single", prompt_status="disabled")
    assert disabled["total"] == 1 and not disabled["rows"][0]["enabled"]
    assert (await plugin.drawer_list("gallery", prompt_type="single", prompt_status="enabled"))["total"] == 0
    assert data_manager.random_preset(1, **flags) is None
    assert not data_manager.get_prompt_matches("画廊a")
    assert data_manager.random_preset(0, **flags)[1].startswith("日出 ")
    assert (await plugin.drawer_set_prompt_enabled(**toggle, enabled=True))["ok"]
    assert data_manager.random_preset(1, **flags)[0] == "画廊a"
    assert data_manager.get_prompt_matches("画廊a") == {"画廊a": "用参考图绘制日出"}
