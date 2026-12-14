"""绘图记录的持久化、失败转移、投递区分、并发隔离与管理页接口。"""
import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from gemini_drawer.core import history, pipeline
from gemini_drawer.core.history import DrawingHistoryStore, DrawingTrace, history_store
from gemini_drawer.core.managers import data_manager, key_manager
from gemini_drawer.core.webui import DrawerWebUI
from gemini_drawer.plugin import GeminiDrawerPlugin
from gemini_drawer.providers import DrawRequest

from test_budget_pipeline import mock_http, fake_keys, endpoint, gemini_ok, _logger  # noqa: F401
from test_draw_command import make_cmd, wire  # noqa: F401
from test_selfie_failover import runtime, configure, invoke, success_response  # noqa: F401


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)


def records():
    return history_store().list_records()["rows"]


def detail():
    return history_store().detail(records()[0]["id"])["payload"]


def image_b64():
    output = BytesIO()
    Image.new("RGB", (800, 600), (42, 90, 140)).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


async def test_success_persists_summary_and_thumbnail_without_reference_or_credentials(mock_http, fake_keys):
    picture = image_b64()
    mock_http["handler"] = lambda _: httpx.Response(200, json={"candidates": [{"content": {
        "parts": [{"inlineData": {"data": picture}}]}}]})
    request = DrawRequest("一只猫 secret-custom-credential", images=[b"reference-private-bytes"], mime_types=["image/png"])
    images, error = await pipeline.run_drawing(request, [endpoint(key="secret-custom-credential")], None, _logger())
    assert images == [picture] and not error
    record = detail()
    assert record["status"] == "success" and record["image_count"] == 1
    assert record["reference_count"] == 1 and record["delivery_status"] == "not_tracked"
    assert record["channel"] == "g" and record["model"] == "m"
    assert record["attempts"][0]["status"] == "success"
    preview = Image.open(BytesIO(base64.b64decode(record["previews"][0].split(",")[1])))
    assert preview.size == (320, 240)
    serialized = json.dumps(record)
    for secret in ("secret-custom-credential", "reference-private-bytes", "https://", picture):
        assert secret not in serialized
    summary = records()[0]
    assert not {"prompt", "previews", "attempts"} & summary.keys()
    assert summary["preview_count"] == 1
    # 新建读取对象模拟重启，数据仍在同一 Bot 的宿主目录中。
    assert DrawingHistoryStore(history_store().path).detail(record["id"])["payload"] == record


async def test_failover_keeps_each_attempt_but_only_one_record(mock_http, fake_keys):
    mock_http["handler"] = lambda r: (httpx.Response(401, text="bad credential secret-first-key")
                                     if "first" in str(r.url) else httpx.Response(200, json=gemini_ok()))
    first = endpoint(key="secret-first-key", url="https://first.example/v1beta/models/m:generateContent")
    second = endpoint(type_="custom_backup", key="secret-second-key")
    await pipeline.run_drawing(DrawRequest("夕阳"), [first, second], None, _logger())
    assert len(records()) == 1
    record = detail()
    assert record["status"] == "success" and record["error"] == ""
    assert [item["status"] for item in record["attempts"]] == ["failed", "success"]
    assert "401" in record["attempts"][0]["error"]
    assert "secret-first-key" not in json.dumps(record)
    assert record["channel"] == "backup"


async def test_failure_without_endpoints_is_visible():
    images, error = await pipeline.run_drawing(DrawRequest("风景"), [], None, _logger())
    assert not images and error
    assert detail()["status"] == "failed" and detail()["error"] == error


async def test_running_record_then_cancellation_is_finalized(monkeypatch):
    entered = asyncio.Event()
    class Provider:
        task_timeout = None
        def build(self, *_):
            from gemini_drawer.providers.base import HttpCall
            return HttpCall(url="https://example.com/generate", json={}, timeout=60)
        async def fetch(self, *_):
            entered.set()
            await asyncio.Event().wait()
    monkeypatch.setattr(pipeline, "resolve_provider", lambda _: Provider())
    task = asyncio.create_task(pipeline.run_drawing(DrawRequest("等待"), [endpoint()], None, _logger()))
    await asyncio.wait_for(entered.wait(), timeout=3)
    assert detail()["status"] == "running"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert detail()["status"] == "cancelled"
    assert detail()["attempts"][0]["status"] == "cancelled"
    assert history.current_trace() is None


async def test_command_records_user_group_and_confirmed_delivery(wire):
    command = make_cmd()
    await command.execute()
    record = detail()
    assert record["source"] == "test_draw"
    assert (record["user_id"], record["group_id"]) == ("456", "123")
    assert record["delivery_status"] == "sent" and record["sent_count"] == 1
    assert len(records()) == 1


async def test_failed_delivery_does_not_report_generation_failure(wire):
    command = make_cmd()
    command.ctx.send.hybrid = AsyncMock(return_value=False)
    await command.execute()
    record = detail()
    assert record["status"] == "success"
    assert record["delivery_status"] == "unknown" and record["sent_count"] == 0
    assert "未确认" in record["delivery_error"]
    assert len(wire["requests"]) == 1


async def test_reference_failure_before_api_is_recorded(wire):
    command = make_cmd()
    command.collect_images = AsyncMock(side_effect=asyncio.TimeoutError)
    await command.execute()
    assert detail()["status"] == "failed"
    assert "参考图" in detail()["error"]
    assert detail()["attempts"] == [] and wire["requests"] == []


async def test_partial_delivery_and_url_result_thumbnail(wire, monkeypatch):
    picture = image_b64()
    from gemini_drawer.commands import base_commands
    download = AsyncMock(return_value=base64.b64decode(picture))
    monkeypatch.setattr(base_commands, "download_image", download)
    from gemini_drawer.providers.gemini import GeminiProvider
    monkeypatch.setattr(GeminiProvider, "fetch", AsyncMock(return_value=[
        "https://images.example.com/result.png?token=private-link-token", picture,
    ]))
    command = make_cmd()
    command.ctx.send.hybrid = AsyncMock(side_effect=[True, False])
    await command.execute()
    record = detail()
    assert record["image_count"] == 2 and record["sent_count"] == 1
    assert record["delivery_status"] == "partial" and record["previews"]
    assert "1/2" in record["delivery_error"]
    assert "private-link-token" not in json.dumps(record)
    download.assert_awaited_once()


@pytest.mark.parametrize("kind", ["selfie", "natural", "autonomous"])
async def test_action_entry_records_generation_and_delivery(runtime, kind):
    configure(runtime, "image", backup=False)
    async def handler(_):
        return success_response("image")
    runtime.handler = handler
    if kind == "selfie":
        await invoke(runtime, "image")
    elif kind == "natural":
        await runtime.plugin.handle_generate_image(prompt="一只猫", stream_id="stream-1", user_id="user-1", group_id="group-1")
    else:
        from gemini_drawer.commands.actions import SelfieGenerateAction
        await runtime.plugin._run_media_tool("gemini_autonomous_draw", SelfieGenerateAction, "stream-1", "selfie",
            {"requested_action": "午后看书", "single_image_only": True, "autonomous_reply": "我在看书"},
            user_id="user-1", group_id="group-1")
    record = detail()
    assert record["source"] == {"selfie": "gemini_selfie", "natural": "gemini_generate_image", "autonomous": "gemini_autonomous_draw"}[kind]
    assert record["status"] == "success" and record["delivery_status"] == "sent"
    assert record["sent_count"] == 1 and len(records()) == 1


async def test_history_write_failure_never_retries_successful_generation(wire, monkeypatch):
    def fail(*_):
        raise OSError("disk full")
    monkeypatch.setattr(DrawingHistoryStore, "save", fail)
    command = make_cmd()
    assert (await command.execute())[1] == "绘图成功"
    assert len(wire["requests"]) == 1 and len(command.ctx.hybrid_calls) == 1


async def test_cancellation_after_send_receipt_preserves_confirmed_delivery(wire, monkeypatch):
    original = DrawingTrace.add_preview
    async def cancel_after_receipt(self, raw):
        if self.record["sent_count"]:
            raise asyncio.CancelledError
        await original(self, raw)
    monkeypatch.setattr(DrawingTrace, "add_preview", cancel_after_receipt)
    command = make_cmd()
    with pytest.raises(asyncio.CancelledError):
        await command.execute()
    record = detail()
    assert record["status"] == "success" and record["delivery_status"] == "sent"
    assert record["sent_count"] == 1 and len(wire["requests"]) == 1


async def test_concurrent_drawings_keep_prompt_and_delivery_separate(wire):
    one, two = make_cmd(), make_cmd()
    one.get_prompt = AsyncMock(return_value="第一只猫")
    two.get_prompt = AsyncMock(return_value="第二只猫")
    two.ctx.send.hybrid = AsyncMock(return_value=False)
    await asyncio.gather(one.execute(), two.execute())
    saved = {history_store().detail(row["id"])["payload"]["prompt"]: row for row in records()}
    assert saved["第一只猫"]["delivery_status"] == "sent"
    assert saved["第二只猫"]["delivery_status"] == "unknown"
    assert len(saved) == 2 and history.current_trace() is None


async def test_history_pagination_full_prompt_search_status_and_readonly_api():
    template = DrawingTrace()
    await template.start(DrawRequest("前缀" * 100 + "查找尾部"))
    store = history_store()
    base = deepcopy(template.record)
    for i in range(45):
        row = {**base, "id": f"record-{i:03}", "started_at": f"2026-12-07T12:00:{i:02}+00:00",
               "status": "failed" if i % 2 else "success"}
        store.save(row)
    web = DrawerWebUI(data_manager, key_manager)
    result = web.list_records("history", "查找尾部", page=2, status="success")
    assert result["total"] == 23 and result["pages"] == 2 and len(result["rows"]) == 3
    assert result["rows"][0]["id"] == "record-004"
    assert web.detail("history", "record-004")["readonly"] is True
    for operation in ("save", "delete", "reset"):
        with pytest.raises(ValueError, match="只读"):
            web.change("history", operation, "record-004", "", {})
    plugin = GeminiDrawerPlugin()
    assert (await plugin.drawer_list("history", status="failed"))["total"] == 22
    assert (await plugin.drawer_detail("history", "record-004"))["ok"] is True
    assert (await plugin.drawer_list("history", status="bad"))["ok"] is False
    assert (await plugin.drawer_list("history", page=0))["ok"] is False
    assert (await plugin.drawer_detail("history", "missing"))["ok"] is False


async def test_concurrent_storage_retention_and_stale_write_protection(monkeypatch):
    trace = DrawingTrace()
    await trace.start(DrawRequest("保留测试"))
    running_id = trace.record["id"]
    base = deepcopy(trace.record)
    monkeypatch.setattr(history, "MAX_RECORDS", 5)
    store = history_store()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(store.save, [
            {**base, "id": str(i), "started_at": f"2026-12-07T12:00:{i:02}+00:00", "status": "success"}
            for i in range(25)
        ]))
    assert {row["id"] for row in records()} == {running_id, "20", "21", "22", "23", "24"}
    newest = store.detail("24")["payload"]
    store.save({**newest, "revision": 9, "delivery_status": "sent"})
    store.save({**newest, "revision": 3, "delivery_status": "pending"})
    assert store.detail("24")["payload"]["delivery_status"] == "sent"


async def test_restart_marks_only_unfinished_records_interrupted():
    trace = DrawingTrace()
    await trace.start(DrawRequest("重启"))
    from gemini_drawer.providers import Endpoint
    await trace.begin_attempt(Endpoint.from_dict(endpoint()), "gemini")
    store = history_store()
    store.save({**trace.record, "id": "finished", "status": "success"})
    store.recover_interrupted()
    record = store.detail(trace.record["id"])["payload"]
    assert record["status"] == "interrupted" and "重启" in record["error"]
    assert record["attempts"][0]["status"] == "interrupted"
    assert store.detail("finished")["payload"]["status"] == "success"
    assert store.list_records("重载", status="interrupted")["total"] == 1


async def test_corrupt_history_is_reported_without_overwriting_file():
    store = history_store()
    store.path.write_bytes(b"broken database")
    plugin = GeminiDrawerPlugin()
    result = await plugin.drawer_list("history")
    assert result["ok"] is False and "drawing_history.sqlite3" in result["message"]
    assert store.path.read_bytes() == b"broken database"
    assert (await plugin.drawer_list("channels"))["ok"] is True


async def test_history_remains_readable_when_channel_data_is_corrupt():
    trace = DrawingTrace()
    await trace.start(DrawRequest("独立历史"))
    data_manager.data_file.write_text("broken config", encoding="utf-8")
    result = await GeminiDrawerPlugin().drawer_list("history")
    assert result["ok"] is True and result["total"] == 1


def test_empty_history_and_literal_search(tmp_path):
    store = DrawingHistoryStore(tmp_path / "drawing_history.sqlite3")
    assert store.list_records()["total"] == 0
    assert not store.path.exists()
    assert store.list_records("%_' OR 1=1")["total"] == 0


def test_webui_contract_exposes_history_only_through_queries():
    from pathlib import Path
    page = json.loads((Path(__file__).parents[1] / "webui.json").read_text())["pages"][0]
    for query in ("list", "detail"):
        assert "history" in page["queries"][query]["parameters"]["kind"]["choices"]
    for action in ("save", "delete"):
        assert "history" not in page["actions"][action]["parameters"]["kind"]["choices"]
