"""单渠道真实生成测试的隔离、有效媒体校验、后台任务与管理页契约。"""
import asyncio
import base64
import json
import logging
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from gemini_drawer.config import GeminiDrawerConfig
from gemini_drawer.core import channel_test, pipeline
from gemini_drawer.core.history import DrawingHistoryStore, history_store, current_trace
from gemini_drawer.core.managers import data_manager, key_manager
from gemini_drawer.plugin import GeminiDrawerPlugin

import test_budget_pipeline as pipeline_tests

mock_http = pipeline_tests.mock_http
fake_keys = pipeline_tests.fake_keys


def picture():
    output = BytesIO()
    Image.new("RGB", (800, 600), "orange").save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


def response(raw=None):
    return httpx.Response(200, json={"candidates": [{"content": {
        "parts": [{"inlineData": {"data": raw or picture()}}]}}]})


@pytest.fixture
def plugin(monkeypatch):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)
    data_manager.data["channels"] = {
        "chosen": {"url": "https://chosen.example/v1beta/models/test-model:generateContent", "key": "chosen-secret",
                   "model": "test-model", "image_size": "2K", "timeout": 35, "enabled": False},
        "other": {"url": "https://other.example/v1beta/models/m:generateContent", "key": "other-secret"},
        "video": {"url": "https://video.example/v1/chat/completions", "key": "video-secret", "is_video": True},
    }
    data_manager.save_data()
    key_manager.add_keys(["second-chosen-secret"], "chosen")
    instance = GeminiDrawerPlugin()
    instance._plugin_config_instance = GeminiDrawerConfig()
    instance._ctx = SimpleNamespace(logger=logging.getLogger("test.channel"))
    return instance


async def start(plugin, name="chosen", **overrides):
    detail = plugin._webui.detail("channels", name)
    args = dict(record_id=name, version=detail["version"], request_id=uuid4().hex, prompt="测试小猫", use_reference=False)
    args.update(overrides)
    return await plugin.drawer_test_channel(**args)


async def finish(plugin, state):
    assert state["ok"], state
    task = plugin._channel_tests.tasks.get(state["job_id"])
    if task:
        await task
    return await plugin.drawer_channel_test_status(state["record_id"], state["job_id"])


async def test_image_success_uses_only_saved_chosen_endpoint_and_records_history(plugin, mock_http, fake_keys):
    before = data_manager.data_file.read_bytes()
    mock_http["handler"] = lambda _: response()
    state = await finish(plugin, await start(plugin, use_reference=True))
    assert state["status"] == "success" and state["width"] == 800 and state["height"] == 600
    assert state["previews"][0].startswith("data:image/jpeg;base64,")
    assert len(mock_http["requests"]) == 1
    req = mock_http["requests"][0]
    assert req.url.host == "chosen.example" and "chosen-secret" in str(req.url)
    body = json.loads(req.content)
    assert body["generationConfig"]["imageConfig"]["imageSize"] == "2K"
    assert body["contents"][0]["parts"][0]["inline_data"]["data"]
    assert mock_http["client_kwargs"][0]["timeout"] == 35
    assert before == data_manager.data_file.read_bytes()
    assert "chosen-secret" not in json.dumps(state)
    record = history_store().detail(state["history_id"])["payload"]
    assert record["source"] == "channel_test" and record["status"] == "success"
    assert record["delivery_status"] == "not_tracked" and record["sent_count"] == 0
    assert record["reference_count"] == 1 and len(record["attempts"]) == 1
    assert current_trace() is None
    row = next(row for row in (await plugin.drawer_list("channels"))["rows"] if row["id"] == "chosen")
    assert row["test"]["status"] == "success" and "previews" not in row["test"]
    assert row["test"]["version"] == row["version"]
    data_manager.data["channels"]["chosen"]["model"] = "changed-model"
    data_manager.save_data()
    changed = next(row for row in (await plugin.drawer_list("channels"))["rows"] if row["id"] == "chosen")
    assert changed["test"]["version"] != changed["version"]
    assert changed["test"]["model"] == "test-model"


async def test_http_failure_does_not_try_second_key_or_other_channel(plugin, mock_http, fake_keys):
    mock_http["handler"] = lambda _: httpx.Response(401, text="invalid chosen-secret at https://private.example/?token=secret")
    state = await finish(plugin, await start(plugin))
    assert state["status"] == "failed" and "401" in state["message"]
    assert len(mock_http["requests"]) == 1
    assert all(secret not in json.dumps(state) for secret in ("chosen-secret", "private.example"))


@pytest.mark.parametrize("raw", [base64.b64encode(b"not an image").decode(), "bad base64"])
async def test_http_success_with_invalid_image_fails(plugin, mock_http, fake_keys, raw):
    mock_http["handler"] = lambda _: response(raw)
    state = await finish(plugin, await start(plugin))
    assert state["status"] == "failed" and not state["previews"]
    assert history_store().detail(state["history_id"])["payload"]["status"] == "failed"
    assert len(mock_http["requests"]) == 1


@pytest.mark.parametrize("download_ok", [True, False])
async def test_url_result_must_download_and_decode_without_new_generation(plugin, monkeypatch, download_ok):
    generate = AsyncMock(return_value=(["https://image.example/result.png?token=private"], ""))
    monkeypatch.setattr(channel_test, "run_drawing", generate)
    download = AsyncMock(return_value=base64.b64decode(picture()) if download_ok else None)
    monkeypatch.setattr(channel_test, "download_image", download)
    # 保留实际追踪生命周期，独立模拟生成返回 URL。
    async def traced(*args, **kwargs):
        await current_trace().start(args[0])
        return await generate(*args, **kwargs)
    monkeypatch.setattr(channel_test, "run_drawing", traced)
    state = await finish(plugin, await start(plugin))
    assert state["status"] == ("success" if download_ok else "failed")
    assert generate.await_count == download.await_count == 1
    assert "image.example" not in json.dumps(state)


async def test_start_returns_immediately_and_duplicate_requests_join_single_job(plugin, monkeypatch):
    release = asyncio.Event()
    async def generate(*args, **kwargs):
        await release.wait()
        return [], "test failure"
    generate = AsyncMock(side_effect=generate)
    monkeypatch.setattr(channel_test, "run_drawing", generate)
    token = uuid4().hex
    first, second = await asyncio.gather(start(plugin, request_id=token), start(plugin))
    assert first["status"] == "running" and second["job_id"] == first["job_id"]
    release.set()
    await finish(plugin, first)
    repeated = await start(plugin, request_id=token)
    assert repeated["job_id"] == first["job_id"] and repeated["status"] == "failed"
    assert generate.await_count == 1


async def test_no_key_or_stale_version_never_submits(plugin, monkeypatch):
    generate = AsyncMock()
    monkeypatch.setattr(channel_test, "run_drawing", generate)
    assert not (await start(plugin, version="stale"))["ok"]
    data_manager.data["channels"]["chosen"].pop("key")
    data_manager.save_data()
    key_manager.record_key_usage("second-chosen-secret", False, force_disable=True, channel="chosen")
    result = await start(plugin)
    assert not result["ok"] and "没有可用 Key" in result["message"]
    assert generate.await_count == 0 and not plugin._channel_tests.jobs


async def test_managed_key_and_old_inline_channel_formats(plugin):
    data_manager.data["channels"]["chosen"].pop("key")
    data_manager.data["channels"]["old"] = "https://old.example/v1/images/generations:sk-old-secret"
    data_manager.save_data()
    web = plugin._webui
    endpoint, video = web.channel_test_endpoint("chosen", web.detail("channels", "chosen")["version"])
    assert endpoint["key"] == "second-chosen-secret" and not video
    endpoint, _ = web.channel_test_endpoint("old", web.detail("channels", "old")["version"])
    assert endpoint["key"] == "sk-old-secret" and endpoint["url"] == "https://old.example/v1/images/generations"


@pytest.mark.parametrize("kwargs", [{"request_id":"invalid"}, {"prompt":"x" * 2001}, {"use_reference":"yes"}])
async def test_input_validation(plugin, kwargs):
    assert not (await start(plugin, **kwargs))["ok"]
    assert not plugin._channel_tests.jobs


async def test_unknown_protocol_and_deleted_channel(plugin):
    data_manager.data["channels"]["chosen"]["url"] = "https://unknown.example/api"
    data_manager.data["channels"]["chosen"].pop("model")
    data_manager.save_data()
    assert not (await start(plugin))["ok"]
    result = await plugin.drawer_test_channel("deleted", "version", uuid4().hex)
    assert not result["ok"] and "不存在" in result["message"]


@pytest.mark.parametrize("valid", [True, False])
async def test_video_runs_only_selected_endpoint_and_checks_result(plugin, monkeypatch, valid):
    data = b"\0\0\0\x18ftypmp42" + b"\0" * 60 if valid else b"not a video"
    generate = AsyncMock(return_value=(base64.b64encode(data).decode(), ""))
    monkeypatch.setattr(channel_test, "process_video_generation", generate)
    state = await finish(plugin, await start(plugin, "video", use_reference=True))
    assert state["status"] == ("success" if valid else "failed")
    args = generate.await_args.args
    assert len(args[3]) == 1 and args[3][0]["type"] == "custom_video"
    assert args[1] and args[2] == "image/png"
    assert "video-secret" not in json.dumps(state)
    assert "history_id" not in state


async def test_timeout_is_failed_and_does_not_retry(plugin, mock_http, fake_keys):
    mock_http["handler"] = lambda _: (_ for _ in ()).throw(httpx.ReadTimeout("timed out"))
    state = await finish(plugin, await start(plugin))
    assert state["status"] == "failed" and "超时" in state["message"]
    assert len(mock_http["requests"]) == 1


async def test_unload_cancels_job_and_stops_new_tests(plugin, monkeypatch):
    started = asyncio.Event()
    async def generate(*args, **kwargs):
        await current_trace().start(args[0])
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(channel_test, "run_drawing", generate)
    state = await start(plugin)
    await started.wait()
    await plugin.on_unload()
    state = await plugin.drawer_channel_test_status("chosen", state["job_id"])
    assert state["status"] == "interrupted"
    assert history_store().detail(state["history_id"])["payload"]["status"] == "cancelled"
    assert not (await start(plugin))["ok"]


async def test_result_lookup_checks_channel_and_reload(plugin, mock_http, fake_keys):
    mock_http["handler"] = lambda _: response()
    state = await finish(plugin, await start(plugin))
    assert not (await plugin.drawer_channel_test_status("other", state["job_id"]))["ok"]
    assert not (await GeminiDrawerPlugin().drawer_channel_test_status("chosen", state["job_id"]))["ok"]


async def test_history_write_error_does_not_fail_or_repeat_generation(plugin, mock_http, fake_keys, monkeypatch):
    mock_http["handler"] = lambda _: response()
    def broken(*args):
        raise OSError("disk full")
    monkeypatch.setattr(DrawingHistoryStore, "save", broken)
    state = await finish(plugin, await start(plugin))
    assert state["status"] == "success" and len(mock_http["requests"]) == 1


async def test_active_test_limit_and_completed_result_retention(plugin, monkeypatch):
    monkeypatch.setattr(channel_test, "MAX_RUNNING", 1)
    monkeypatch.setattr(channel_test, "MAX_JOBS", 2)
    release = asyncio.Event()
    async def generate(*args, **kwargs):
        await release.wait()
        return [], "failed"
    monkeypatch.setattr(channel_test, "run_drawing", generate)
    first = await start(plugin)
    assert not (await start(plugin, "other"))["ok"]
    release.set()
    await finish(plugin, first)
    for _ in range(3):
        await finish(plugin, await start(plugin))
    assert len(plugin._channel_tests.jobs) == 2
    assert len(plugin._channel_tests.latest) == 1
    assert not (await plugin.drawer_channel_test_status("chosen", first["job_id"]))["ok"]


async def test_outer_timeout_reports_failure(plugin, monkeypatch):
    monkeypatch.setattr(channel_test, "run_drawing", AsyncMock(side_effect=TimeoutError()))
    state = await finish(plugin, await start(plugin))
    assert state["status"] == "failed" and "超时" in state["message"]


def test_ui_contract_marks_generation_as_action_and_result_as_query():
    root = Path(__file__).parents[1]
    page = json.loads((root / "webui.json").read_text())["pages"][0]
    assert page["actions"]["test_channel"]["api"] == "drawer_test_channel"
    assert page["queries"]["channel_test_status"]["api"] == "drawer_channel_test_status"
    assert "test_channel" not in page["queries"]


async def test_channel_test_skips_disabled_inline_and_accounts_correct_channel(plugin, mock_http):
    key_manager.add_keys(["chosen-secret"], "chosen")
    key_manager.record_key_usage("chosen-secret", False, force_disable=True, channel="chosen")
    key_manager.add_keys(["second-chosen-secret"], "other")
    mock_http["handler"] = lambda _: response()
    state = await finish(plugin, await start(plugin))
    assert state["status"] == "success"
    assert mock_http["requests"][0].url.params["key"] == "second-chosen-secret"
    chosen, disabled, other = key_manager.get_all_keys()
    assert chosen["last_used"] and disabled["status"] == "disabled"
    assert other["last_used"] is None
