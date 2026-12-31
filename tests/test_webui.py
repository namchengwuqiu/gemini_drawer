"""管理页面的真实 JSON 写回、并发统计和编辑冲突测试。"""

from concurrent.futures import ThreadPoolExecutor

import json

import pytest

from gemini_drawer.core.managers import DataManager, KeyManager
from gemini_drawer.core.webui import DrawerWebUI


@pytest.fixture
def store(tmp_path):
    data_file = tmp_path / "data.json"
    keys_file = tmp_path / "keys.json"
    data_file.write_text(json.dumps({"channels": {"google": {"url": "https://example.com/v1/images/generations",
                                                            "key": "legacy-secret", "custom": {"nested": True}}},
                                     "prompts": {"头像": "人物头像"}, "other": "preserve"}), encoding="utf-8")
    keys_file.write_text(json.dumps({"keys": [{"value": "test-secret-key-one", "type": "google", "status": "active",
                                              "error_count": 2, "last_used": "yesterday", "max_errors": 5,
                                              "custom": "preserve"}], "current_index": 7}), encoding="utf-8")
    config_file = tmp_path / "config.toml"
    config_file.write_text('[plugin]\nenabled = true\n', encoding="utf-8")
    data = DataManager(data_file)
    keys = KeyManager(keys_file)
    return DrawerWebUI(data, keys), data, keys, config_file


def test_prompt_crud_only_writes_data_json(store):
    web, data, keys, config = store
    old_keys, old_config = keys.keys_file.read_bytes(), config.read_bytes()
    web.change("prompts", "save", "风景", "", {"text": "山与海"})
    detail = web.detail("prompts", "风景")
    web.change("prompts", "save", "风景", detail["version"], {"text": "日落下的山与海"})
    assert data.get_prompts()["风景"] == "日落下的山与海"
    detail = web.detail("prompts", "风景")
    web.change("prompts", "delete", "风景", detail["version"], {})
    assert data.get_prompts() == {"头像": "人物头像"}
    assert json.loads(data.data_file.read_text())["other"] == "preserve"
    assert old_keys == keys.keys_file.read_bytes()
    assert old_config == config.read_bytes()


def test_channel_preserves_inline_key_and_unknown_fields(store):
    web, data, _, _ = store
    detail = web.detail("channels", "google")
    assert detail["has_key"] and detail["payload"]["key"] == ""
    assert "legacy-secret" not in json.dumps(detail)
    web.change("channels", "save", "google", detail["version"], {"url": "https://example.com/new", "key": "",
                                                               "model": "model-2", "protocol": "images_json"})
    channel = data.get_channels()["google"]
    assert channel["custom"] == {"nested": True}
    assert channel["key"] == "legacy-secret"
    assert channel["model"] == "model-2"
    detail = web.detail("channels", "google")
    web.change("channels", "save", "google", detail["version"], {"clear_key": True, "protocol": ""})
    assert "key" not in data.get_channels()["google"]
    assert "protocol" not in data.get_channels()["google"]


def test_listing_is_paginated_searches_full_prompt_and_masks_keys(store):
    web, data, _, _ = store
    data.data["prompts"] = {f"名称{i}": "前缀" * 100 + "全文匹配" for i in range(45)}
    data.save_data()
    result = web.list_records("prompts", "全文匹配", 2)
    assert result["total"] == 45 and len(result["rows"]) == 20 and result["pages"] == 3
    assert web.list_records("prompts", "名称1")["total"] == 11
    key_result = web.list_records("keys")
    detail = web.detail("keys", key_result["rows"][0]["id"])
    assert "test-secret-key-one" not in json.dumps(key_result)
    assert "test-secret-key-one" not in json.dumps(detail)
    assert detail["payload"]["value"] == ""


def test_local_prompt_list_updates_reference_count_after_edit(store):
    web, _, _, _ = store
    row, = web.list_records("prompts", search="头像")["rows"]
    assert row["minimum_reference_images"] == 0  # “人物头像”未指定参考图

    prefix = "保留构图。" * 40
    web.change("prompts", "save", row["id"], row["version"], {
        "text": prefix + "使用图一、图二和图三的角色合影。",
    })

    updated, = web.list_records("prompts", search="头像")["rows"]
    assert updated["preview"] == prefix[:160]
    assert updated["minimum_reference_images"] == 3


def test_edit_conflict_does_not_overwrite_new_content(store):
    web, data, _, _ = store
    detail = web.detail("prompts", "头像")
    data.update_prompt("头像", "聊天指令已修改")
    before = data.data_file.read_bytes()
    with pytest.raises(ValueError, match="其他操作"):
        web.change("prompts", "save", "头像", detail["version"], {"text": "页面旧内容"})
    assert data.data_file.read_bytes() == before
    with pytest.raises(ValueError, match="已存在"):
        web.change("prompts", "save", "头像", "", {"text": "重复新增"})


def test_key_edit_keeps_latest_usage_state_order_and_unknown_fields(store):
    web, data, keys, config = store
    keys.add_keys(["test-secret-key-two"], "google")
    detail = web.detail("keys", web.list_records("keys")["rows"][0]["id"])
    old_data, old_config = data.data_file.read_bytes(), config.read_bytes()
    keys.record_key_usage("test-secret-key-one", False, force_disable=True, channel="google")
    # 记账会更新 last_used；页面编辑必须保留这次记账后的最新值
    latest_last_used = json.loads(keys.keys_file.read_text())["keys"][0]["last_used"]
    assert latest_last_used != "yesterday"
    web.change("keys", "save", detail["id"], detail["version"], {"value": "", "max_errors": 9, "type": "google"})
    saved = json.loads(keys.keys_file.read_text())
    assert [key["value"] for key in saved["keys"]] == ["test-secret-key-one", "test-secret-key-two"]
    key = saved["keys"][0]
    assert key["error_count"] == 3 and key["status"] == "disabled"
    assert key["last_used"] == latest_last_used and key["custom"] == "preserve" and key["max_errors"] == 9
    assert saved["current_index"] == 7
    assert data.data_file.read_bytes() == old_data and config.read_bytes() == old_config
    detail = web.detail("keys", detail["id"])
    web.change("keys", "reset", detail["id"], detail["version"], {})
    assert keys.get_all_keys()[0]["status"] == "active" and keys.get_all_keys()[0]["error_count"] == 0


def test_key_add_replace_delete_and_duplicate_validation(store):
    web, _, keys, _ = store
    result = web.change("keys", "save", "", "", {"value": "new-test-key", "type": "google"})
    detail = web.detail("keys", result["id"])
    with pytest.raises(ValueError, match="已存在"):
        web.change("keys", "save", "", "", {"value": "new-test-key", "type": "google"})
    result = web.change("keys", "save", detail["id"], detail["version"], {"value": "replacement-test-key"})
    assert keys.get_all_keys()[1]["value"] == "replacement-test-key"
    detail = web.detail("keys", result["id"])
    web.change("keys", "delete", detail["id"], detail["version"], {})
    assert len(keys.get_all_keys()) == 1


def test_corrupt_file_is_not_overwritten(store):
    web, data, _, _ = store
    data.data_file.write_text('{"channels":', encoding="utf-8")
    before = data.data_file.read_bytes()
    with pytest.raises(ValueError, match="JSON 格式"):
        web.change("prompts", "save", "新记录", "", {"text": "新内容"})
    assert data.data_file.read_bytes() == before


def test_write_error_is_reported(store, monkeypatch):
    web, data, _, _ = store
    before = data.data_file.read_bytes()
    def fail(*args, **kwargs):
        raise PermissionError("read only")
    monkeypatch.setattr(data, "save_data", fail)
    with pytest.raises(PermissionError):
        web.change("prompts", "save", "新记录", "", {"text": "新内容"})
    assert data.data_file.read_bytes() == before


@pytest.mark.parametrize("payload", [
    {"url": "file:///etc/passwd"}, {"url": "https://example.com", "protocol": "seedance_video"},
    {"url": "https://example.com", "enabled": "yes"},
])
def test_invalid_channel_is_not_saved(store, payload):
    web, data, _, _ = store
    before = data.data_file.read_bytes()
    with pytest.raises(ValueError):
        web.change("channels", "save", "bad", "", payload)
    assert data.data_file.read_bytes() == before


def test_unknown_channel_url_requires_explicit_protocol(store):
    """与 /添加渠道 一致：无法识别类型的 URL 必须显式指定协议（F10）。"""
    web, data, _, _ = store
    before = data.data_file.read_bytes()
    with pytest.raises(ValueError, match="显式指定"):
        web.change("channels", "save", "newbad", "", {"url": "https://example.com/weird-path"})
    assert data.data_file.read_bytes() == before

    web.change("channels", "save", "newbad", "",
               {"url": "https://example.com/weird-path", "protocol": "images_json"})
    assert data.get_channels()["newbad"]["protocol"] == "images_json"

    # 仅清除协议、不重新提交 URL 的存量编辑仍可保存（不追溯卡死旧记录）。
    detail = web.detail("channels", "newbad")
    web.change("channels", "save", "newbad", detail["version"], {"protocol": ""})
    assert "protocol" not in data.get_channels()["newbad"]


def test_concurrent_usage_updates_and_new_records_are_not_lost(store):
    web, data, keys, _ = store
    def record_usage(_):
        keys.record_key_usage("test-secret-key-one", False, channel="google")
    def add_prompt(index):
        web.change("prompts", "save", f"并发{index}", "", {"text": "提示词"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record_usage, range(20)))
        list(pool.map(add_prompt, range(20)))
    assert keys.get_all_keys()[0]["error_count"] == 22
    assert len(data.get_prompts()) == 21


def test_two_managers_reload_before_chat_mutation(store):
    web, data, keys, _ = store
    other_data = DataManager(data.data_file)
    other_keys = KeyManager(keys.keys_file)
    web.change("prompts", "save", "页面新增", "", {"text": "保留"})
    other_data.add_prompt("聊天新增", "保留")
    assert set(data.get_prompts()) == {"头像", "页面新增", "聊天新增"}
    keys.add_keys(["another-test-key"], "google")
    other_keys.set_key_error_limit("google", 1, 10)
    assert len(keys.get_all_keys()) == 2
    assert keys.get_all_keys()[0]["max_errors"] == 10


def test_reused_key_and_historical_duplicates_remain_individual_records(store):
    web, data, keys, _ = store
    data.add_channel("other", {"url": "https://example.com/v1/images/generations"})
    first = dict(keys.get_all_keys()[0])
    keys.config["keys"] += [{**first, "type": "other"}, dict(first)]
    keys.save_config(keys.config)
    rows = web.list_records("keys")["rows"]
    assert len(rows) == 3 and len({row["id"] for row in rows}) == 3
    detail = web.detail("keys", rows[0]["id"])
    web.change("keys", "save", detail["id"], detail["version"], {"max_errors": 10})
    saved = keys.get_all_keys()
    assert [key["max_errors"] for key in saved] == [10, 5, 5]
    detail = web.detail("keys", rows[2]["id"])
    web.change("keys", "delete", detail["id"], detail["version"], {})
    assert [key["type"] for key in keys.get_all_keys()] == ["google", "other"]


def test_same_key_can_be_added_for_another_channel(store):
    web, data, keys, _ = store
    data.add_channel("other", {"url": "https://example.com/v1/images/generations"})
    web.change("keys", "save", "", "", {"value": "test-secret-key-one", "type": "other"})
    assert len(keys.get_all_keys()) == 2


def test_channel_view_joins_keys_without_modifying_either_file(store):
    web, data, keys, config = store
    data.add_channel("other", {"url": "https://example.com/other"})
    keys.add_keys([f"extra-test-key-{index}" for index in range(24)], "google")
    keys.add_keys(["other-channel-test-key"], "other")
    before = [file.read_bytes() for file in (data.data_file, keys.keys_file, config)]
    result = web.list_records("channels")
    google, other = result["rows"]
    assert google["key_count"] == 25 and len(google["keys"]) == 5
    assert google["has_inline_key"] is True
    assert other["key_count"] == 1 and other["keys"][0]["channel"] == "other"
    second_page = web.list_records("keys", channel="google", page=2)
    assert second_page["total"] == 25 and len(second_page["rows"]) == 5
    assert all(row["channel"] == "google" for row in second_page["rows"])
    assert "test-secret-key-one" not in json.dumps(result)
    assert [file.read_bytes() for file in (data.data_file, keys.keys_file, config)] == before


def test_orphan_keys_are_visible_after_channel_deletion(store):
    web, data, keys, _ = store
    data.delete_channel("google")
    joined = web.list_records("channels")
    assert joined["rows"] == []
    assert joined["unassigned"]["total"] == 1
    detail = web.detail("keys", joined["unassigned"]["rows"][0]["id"])
    web.change("keys", "save", detail["id"], detail["version"], {"type": "google", "max_errors": 10})
    assert keys.get_all_keys()[0]["max_errors"] == 10


def test_channel_search_finds_keys_and_legacy_key_ownership(store):
    web, _, keys, _ = store
    keys.config["keys"][0].pop("type")
    keys.config["keys"][0]["status"] = "disabled"
    keys.save_config(keys.config)
    joined = web.list_records("channels", search="disabled")
    assert joined["total"] == 1 and joined["rows"][0]["keys"][0]["channel"] == "google"
    assert web.list_records("keys", channel="google")["total"] == 1


def test_banana_readonly_listing_search_and_full_detail(store):
    web, data, keys, config = store
    banana = {"synced_at": "2026-10-13T18:00:00+08:00", "remote_last_updated": "2026-10-12",
              "prompts": {f"大香蕉/风景/词条{i}": {"content": "前缀" * 100 + "全文匹配",
                                                 "section_title": "风景", "source_title": f"词条{i}",
                                                 "restricted": i % 2 == 0} for i in range(25)}}
    data.save_banana_data(banana)
    before = [path.read_bytes() for path in (data.data_file, data.banana_file, keys.keys_file, config)]
    result = web.list_records("banana", search="全文匹配", page=2)
    assert result["total"] == 25 and len(result["rows"]) == 5
    assert result["banana"]["readonly"] and result["banana"]["remote_last_updated"] == "2026-10-12"
    assert result["counts"]["banana"] == 25
    assert web.list_records("banana", search="风景")["total"] == 25
    detail = web.detail("banana", result["rows"][0]["id"])
    assert detail["readonly"] and detail["payload"]["text"].endswith("全文匹配")
    assert [path.read_bytes() for path in (data.data_file, data.banana_file, keys.keys_file, config)] == before


def test_banana_page_shows_callable_numbered_names(store):
    web, data, _, _ = store
    data.save_banana_data({"prompts": {
        "大香蕉/B/举猫猫": {"content": "second", "source_title": "举猫猫"},
        "大香蕉/A/举猫猫": {"content": "first", "source_title": "举猫猫"},
    }})
    before = data.banana_file.read_bytes()
    result = web.list_records("banana", search="举猫猫2")
    assert result["total"] == 1
    row = result["rows"][0]
    assert row["name"] == "举猫猫2" and row["id"] == "大香蕉/B/举猫猫"
    detail = web.detail("banana", row["id"])
    assert detail["payload"]["command"] == "/文生图+举猫猫2"
    assert data.get_prompt_matches(row["name"]) == {row["name"]: "second"}
    assert data.banana_file.read_bytes() == before


def test_banana_page_classifies_old_entries_and_suggests_multi_command(store):
    web, data, _, _ = store
    key = "大香蕉/动漫 SFW/三人比心"
    data.save_banana_data({"prompts": {key: "画出图一、图二、图三的角色一起比心"}})

    assert web.list_records("banana")["rows"][0]["minimum_reference_images"] == 3
    detail = web.detail("banana", key)["payload"]
    assert detail["minimum_reference_images"] == 3
    assert detail["command"] == "/多图+三人比心"


@pytest.mark.parametrize("operation", ["save", "delete", "reset"])
def test_banana_mutations_are_rejected_without_changing_files(store, operation):
    web, data, keys, config = store
    data.save_banana_data({"prompts": {"旧格式": "只读词条"}})
    before = [path.read_bytes() for path in (data.data_file, data.banana_file, keys.keys_file, config)]
    with pytest.raises(ValueError, match="只读"):
        web.change("banana", operation, "旧格式", "", {"text": "覆盖"})
    assert web.detail("banana", "旧格式")["payload"]["text"] == "只读词条"
    assert [path.read_bytes() for path in (data.data_file, data.banana_file, keys.keys_file, config)] == before


def test_banana_missing_and_corrupt_file_are_distinguished(store):
    web, data, _, _ = store
    assert web.list_records("banana")["total"] == 0
    data.banana_file.write_text('{"prompts":', encoding="utf-8")
    with pytest.raises(ValueError, match="JSON 格式"):
        web.list_records("banana")
    assert data.banana_file.read_text() == '{"prompts":'


def test_channel_request_order_save_list_clear_and_runtime(store, monkeypatch):
    from gemini_drawer.core import endpoints
    web, data, keys, _ = store
    monkeypatch.setattr(endpoints, "data_manager", data)
    monkeypatch.setattr(endpoints, "key_manager", keys)
    web.change("channels", "save", "preferred", "", {
        "url": "https://example.com/v1/images/generations", "key": "preferred-key", "request_order": 1})
    assert endpoints.build_drawing_endpoints()[0]["type"] == "custom_preferred"
    assert next(row for row in web.list_records("channels")["rows"] if row["id"] == "preferred")["request_order"] == 1
    assert json.loads(data.data_file.read_text())["channels"]["preferred"]["request_order"] == 1
    detail = web.detail("channels", "preferred")
    web.change("channels", "save", "preferred", detail["version"], {"request_order": None})
    assert "request_order" not in data.get_channels()["preferred"]
    assert endpoints.build_drawing_endpoints()[0]["type"] == "custom_google"


@pytest.mark.parametrize("invalid", [True, 0, -1, 1.5, "1", {}, [], 2147483648])
def test_channel_request_order_invalid_does_not_write(store, invalid):
    web, data, _, _ = store
    before = data.data_file.read_bytes()
    detail = web.detail("channels", "google")
    with pytest.raises(ValueError, match="请求顺序"):
        web.change("channels", "save", "google", detail["version"], {"request_order": invalid})
    assert data.data_file.read_bytes() == before


def test_channel_media_filter_before_pagination_and_with_search(store):
    web, data, _, _ = store
    data.data["channels"] = {
        **{f"image-{i}": {"url": "https://example.com/v1/images/generations"} for i in range(25)},
        **{f"video-{i}": {"url": "https://example.com/video", "is_video": True} for i in range(23)},
        "legacy": "https://example.com/v1/images/generations:sk-legacy",
    }
    data.save_data()
    images = web.list_records("channels", media_type="image", page=2)
    assert images["total"] == 26 and len(images["rows"]) == 6
    assert all(not row["is_video"] for row in images["rows"])
    videos = web.list_records("channels", media_type="video", page=2)
    assert videos["total"] == 23 and len(videos["rows"]) == 3
    assert all(row["is_video"] for row in videos["rows"])
    assert web.list_records("channels", media_type="video", search="image")["total"] == 0
    assert web.list_records("channels")["total"] == 49
    assert web.list_records("prompts", media_type="video")["total"] == 1
    with pytest.raises(ValueError, match="渠道类型"):
        web.list_records("channels", media_type="invalid")


def test_channel_wait_limit_save_clear_and_validation(store):
    web, data, _, _ = store
    for timeout in (240, 0.5, None):
        detail = web.detail('channels', 'google')
        web.change('channels', 'save', 'google', detail['version'], {'timeout': timeout})
        assert data.get_channels()['google'].get('timeout') == timeout
    for timeout in (0, -1, True, '240', float('inf'), float('nan')):
        detail = web.detail('channels', 'google')
        with pytest.raises(ValueError, match='等待上限'):
            web.change('channels', 'save', 'google', detail['version'], {'timeout': timeout})


@pytest.mark.parametrize(("channel", "size", "expected", "defaults"), [
    (
        {"url": "https://example.com/v1beta/models/gemini-3.1-flash-image:generateContent"}, "2k",
        {"generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": {"imageSize": "2K"}}},
        {},
    ),
    (
        {"url": "https://example.com/v1/chat/completions", "model": "gemini-3.1-flash-image"}, "2k",
        {"extra_body": {"google": {"image_config": {"image_size": "2K"}}}},
        {"model": "gemini-3.1-flash-image"},
    ),
    (
        {"url": "https://example.com/v1/chat/completions", "model": "gemini/gemini-nano-banana-2.1-4k"}, "2k",
        {"model": "gemini/gemini-nano-banana-2.1-2k"},
        {"model": "gemini/gemini-nano-banana-2.1-4k"},
    ),
    (
        {"url": "https://example.com/v1/chat/completions", "model": "gemini-nano-banana-2.1-4k"}, "1k",
        {"model": "gemini-nano-banana-2.1", "image_config": {"image_size": "1K"}},
        {"model": "gemini-nano-banana-2.1-4k"},
    ),
    (
        {"url": "https://example.com/v1/chat/completions", "model": "third-party-model"}, "2k",
        {"image_config": {"image_size": "2K"}},
        {"model": "third-party-model"},
    ),
    (
        {"url": "https://example.com/v1/chat/completions", "model": "gpt-image-2"}, "2k",
        {"image_config": {"image_size": "2K"}},
        {"model": "gpt-image-2"},
    ),
    (
        {"url": "https://example.com/v1/images/generations", "model": "gpt-image-2"}, "4k",
        {"size": "3840x2160"},
        {"size": "auto"},
    ),
    (
        {"url": "https://example.com/v1/images/generations", "model": "doubao-seedream-4-5-251128"}, "4k",
        {"size": "4K"},
        {"size": "2k"},
    ),
    (
        {"url": "https://example.com/v1/images/generations", "model": "agnes-image-2.5-flash"}, "1k",
        {"size": "1K"},
        {"size": "2K"},
    ),
])
def test_channel_image_size_save_request_and_clear(store, monkeypatch, channel, size, expected, defaults):
    from gemini_drawer.core import endpoints
    from gemini_drawer.providers import DrawRequest, Endpoint, resolve_provider

    web, data, keys, _ = store
    monkeypatch.setattr(endpoints, "data_manager", data)
    monkeypatch.setattr(endpoints, "key_manager", keys)
    web.change("channels", "save", "drawing", "", {**channel, "key": "inline-test-key", "image_size": size})
    keys.add_keys(["managed-test-key"], "drawing")
    row = next(row for row in web.list_records("channels")["rows"] if row["id"] == "drawing")
    assert row["image_size"] == size.upper()
    detail = web.detail("channels", "drawing")
    assert detail["payload"]["image_size"] == size.upper()

    def bodies():
        items = [ep for ep in endpoints.build_drawing_endpoints() if ep["type"] == "custom_drawing"]
        assert len(items) == 2
        for ep in items:
            endpoint = Endpoint.from_dict(ep)
            provider = resolve_provider(endpoint)
            for request in (DrawRequest(prompt="画一只猫"),
                            DrawRequest(prompt="画一只猫", images=[b"png"], mime_types=["image/png"])):
                call = provider.build(endpoint, request)
                yield call.data if call.files else call.json

    for body in bodies():
        assert {key: body[key] for key in expected} == expected
    web.change("channels", "save", "drawing", detail["version"], {"image_size": ""})
    assert "image_size" not in data.get_channels()["drawing"]
    for body in bodies():
        assert {key: body[key] for key in defaults} == defaults
        assert not (expected.keys() - defaults.keys()) & body.keys()


@pytest.mark.parametrize(("patch", "message"), [
    ({"image_size": "8K"}, "只支持 1K"),
    ({"image_size": "2K", "is_video": True}, "仅适用于图片渠道"),
])
def test_invalid_channel_image_size_does_not_write(store, patch, message):
    web, data, _, _ = store
    before = data.data_file.read_bytes()
    with pytest.raises(ValueError, match=message):
        web.change("channels", "save", "invalid", "", {
            "url": "https://example.com/v1/chat/completions",
            "model": "gemini-3.1-flash-image",
            **patch,
        })
    assert data.data_file.read_bytes() == before


def test_inferred_key_cannot_be_added_twice_and_remains_editable(store):
    web, _, keys, _ = store
    keys.save_config({"keys": [{"value": "legacy", "status": "active"}]})
    with pytest.raises(ValueError, match="已存在"):
        web.change("keys", "save", "", "", {"value": "legacy", "type": "google"})
    row, = web.list_records("keys")["rows"]
    web.change("keys", "save", row["id"], row["version"], {"max_errors": 9})
    key, = keys.get_all_keys()
    assert key["type"] == "google" and key["max_errors"] == 9


def test_inline_duplicate_warning_is_channel_scoped_and_masked(store):
    web, data, keys, _ = store
    data.add_channel("other", {"url": "https://example.com/other"})
    keys.add_keys(["legacy-secret"], "other")
    assert not web.list_records("channels")["rows"][0]["duplicate_inline_key"]
    keys.add_keys(["legacy-secret"], "google")
    result = web.list_records("channels")
    assert result["rows"][0]["duplicate_inline_key"]
    assert "legacy-secret" not in json.dumps(result)


def test_prompt_switch_persists_and_preserves_edits(store):
    web, data, _, _ = store
    row = web.list_records("prompts")["rows"][0]
    assert row["enabled"]
    web.set_prompt_enabled("prompts", "头像", row["version"], False)
    assert not web.list_records("prompts")["rows"][0]["enabled"]
    assert not DataManager(data.data_file).get_prompt_matches("头像")
    web.change("prompts", "save", "头像", row["version"], {"text": "新头像"})
    assert not data.get_effective_prompts(include_banana=False)
    with pytest.raises(ValueError, match="刷新"):
        web.set_prompt_enabled("prompts", "头像", row["version"], True)
    version = web.detail("prompts", "头像")["version"]
    web.set_prompt_enabled("prompts", "头像", version, True)
    assert data.get_prompt_matches("头像") == {"头像": "新头像"}
    web.set_prompt_enabled("prompts", "头像", version, False)
    web.change("prompts", "delete", "头像", version, {})
    data.add_prompt("头像", "重建")
    assert data.get_prompts() == {"头像": "重建"}


def test_banana_switch_preserves_aliases_and_survives_sync(store):
    web, data, _, _ = store
    first, second = "大香蕉/A/猫", "大香蕉/B/猫"
    data.save_banana_data({"prompts": {first: "a", second: "b"}})
    before = data.banana_file.read_bytes()
    row = web.list_records("banana", "猫1")["rows"][0]
    web.set_prompt_enabled("banana", first, row["version"], False)
    assert data.banana_file.read_bytes() == before
    assert data.get_banana_prompts() == {second: "b"}
    assert not data.get_prompt_matches(first)
    assert not data.get_prompt_matches("猫1")
    assert data.get_effective_prompts(short_names=True) == {"头像": "人物头像", "猫2": "b"}
    data.save_banana_data({"prompts": {second: "b", first: "updated"}})
    result = web.list_records("banana", "猫1")
    assert result["counts"]["banana"] == 2
    assert not result["rows"][0]["enabled"]
    assert not data.get_prompt_matches("猫1", show_restricted=True)
    assert web.detail("banana", first)["payload"]["text"] == "updated"
    web.set_prompt_enabled("banana", first, result["rows"][0]["version"], True)
    assert data.get_prompt_matches("猫1") == {"猫1": "updated"}


def test_disabled_local_name_cannot_fall_through_to_banana(store):
    web, data, _, _ = store
    data.save_banana_data({"prompts": {"大香蕉/A/头像": "扩展"}})
    web.set_prompt_enabled("prompts", "头像", web.detail("prompts", "头像")["version"], False)
    assert not data.get_prompt_matches("头像")
    assert data.get_prompt_matches("头像1") == {"头像1": "扩展"}


@pytest.mark.parametrize("kind", ["prompts", "banana"])
def test_prompt_status_filter_before_paging_and_after_enable(store, kind):
    web, data, _, _ = store
    prompts = {f"预设{i}": f"风景 {i}" for i in range(44)}
    if kind == "banana":
        data.save_banana_data({"prompts": prompts})
    else:
        data.data["prompts"] = prompts
    data.data[f"disabled_{kind}"] = {f"预设{i}": True for i in range(0, 42, 2)}
    data.save_data()
    assert web.list_records(kind)["total"] == 44
    assert web.list_records(kind, prompt_status="enabled")["total"] == 23
    result = web.list_records(kind, "风景", page=2, prompt_status="disabled")
    assert result["total"] == 21 and result["pages"] == 2
    row, = result["rows"]
    assert row["id"] == "预设40" and not row["enabled"]
    web.set_prompt_enabled(kind, row["id"], row["version"], True)
    result = web.list_records(kind, page=2, prompt_status="disabled")
    assert result["page"] == 1 and result["total"] == 20
    assert web.list_records(kind, "风景 40", prompt_status="disabled")["total"] == 0
    assert web.list_records(kind, "风景 40", prompt_status="enabled")["total"] == 1
    with pytest.raises(ValueError, match="提示词状态"):
        web.list_records(kind, prompt_status="invalid")


def test_gallery_import_pools_and_disable(store):
    from gemini_drawer.core.gallery_import import build

    web, data, _, _ = store
    records = [
        ("01", "日出", "自然风景", "山", '山上的{argument name="time" default="黎明"}'),
        ("02", "重复", "自然风景", "山", "山上的黎明"),
        ("03", "转绘", "人物", "动漫", "把参考图变成手绘插画"),
        ("on-9", "合影", "人物", "组合", "合并两张参考图"),
        ("05", "不参与", "性感写真", "写真", "一片海"),
        ("06", "未填写", "海报", "设计", "【主体】 的海报"),
        ("07", "无内容", "海报", "设计", " "),
    ]
    assert build(records, data.data_dir) == {"total": 7, "empty": 1, "duplicate": 1, "imported": 5}
    data.save_banana_data({"prompts": {"旧库": "一只猫"}})
    flags = dict(include_banana=False, include_gallery=True, show_restricted=False)
    data.delete_prompt("头像")
    assert data.random_preset(0, **flags) == ("画廊01", "山上的黎明")
    assert data.random_preset(1, **flags) == ("画廊03", "把参考图变成手绘插画")
    assert not data.get_prompt_matches("画廊05")
    assert data.get_prompt_matches("画廊05", show_restricted=True) == {"画廊05": "一片海"}
    assert not data.get_prompt_matches("画廊01", include_gallery=False)
    assert data.get_prompt_matches("画廊01", include_banana=False) == {"画廊01": "山上的黎明"}
    assert web.detail("gallery", "画廊on-9")["payload"]["command"] == "/多图+画廊on-9"
    result = web.list_records("gallery", "黎明")
    assert result["counts"]["gallery"] == 5
    row, = result["rows"]
    assert row["minimum_reference_images"] == 0
    web.set_prompt_enabled("gallery", row["id"], row["version"], False)
    assert not data.get_prompt_matches("画廊01")
    assert data.random_preset(0, **flags) is None
    assert web.list_records("gallery", prompt_status="disabled")["total"] == 1
    assert data.get_prompt_matches("旧库") == {"旧库": "一只猫"}
    build(records, data.data_dir)
    assert not data.get_prompt_matches("画廊01")
    web.set_prompt_enabled("gallery", row["id"], row["version"], True)
    assert data.random_preset(0, **flags) == ("画廊01", "山上的黎明")


def test_banana_reference_filter_combines_with_search_status_and_paging(store):
    web, data, _, _ = store
    entries = {f"大香蕉/山/{i}": f"山间日出 {i}" for i in range(23)}
    entries.update({
        "大香蕉/A/日出": {"source_title": "日出", "content": "按参考图画山间日出"},
        "大香蕉/B/日出": {"source_title": "日出", "content": "融合三张参考图"},
        "大香蕉/C/合成": "使用图一和图二合成一张",
        "大香蕉/D/海": "海边黄昏",
    })
    data.save_banana_data({"prompts": entries})
    data.data["disabled_banana"] = {"大香蕉/山/1": True}
    data.save_data()
    assert web.list_records("banana")["total"] == len(entries)
    result = web.list_records("banana", "山间", page=2, prompt_type="text", prompt_status="enabled")
    assert result["total"] == 22 and len(result["rows"]) == 2
    assert all(row["minimum_reference_images"] == 0 for row in result["rows"])
    assert web.list_records("banana", prompt_status="disabled", prompt_type="text")["total"] == 1
    single, = web.list_records("banana", prompt_type="single")["rows"]
    assert single["name"] == "日出1" and single["minimum_reference_images"] == 1
    multi = web.list_records("banana", prompt_type="multi")
    assert [(row["name"], row["minimum_reference_images"]) for row in multi["rows"]] == [("日出2", 3), ("合成", 2)]
    assert web.list_records("banana", "海边", prompt_type="multi")["total"] == 0
    with pytest.raises(ValueError, match="类型"):
        web.list_records("banana", prompt_type="invalid")


@pytest.mark.parametrize("content, prefix", [
    ("满天星斗", "/文生图+"), ("重绘原图", "/+"), ("融合两张参考图", "/多图+"),
])
def test_local_prompt_detail_command(store, content, prefix):
    web, data, _, _ = store
    data.add_prompt("星空", content)
    assert web.detail("prompts", "星空")["payload"]["command"] == prefix + "星空"


def test_local_classification_filter_before_paging(store):
    web, data, _, _ = store
    data.data["prompts"] = {f"日出{i}": f"山间清晨 {i}" for i in range(25)}
    data.data["prompts"].update({"合影": "融合三张参考图", "夕阳": "海边"})
    data.data["disabled_prompts"] = {"日出0": True}
    data.save_data()
    row = web.detail("prompts", "日出1")
    web.set_prompt_type("prompts", "日出1", row["version"], "single")
    page = web.list_records("prompts", "山间", page=2, prompt_status="enabled", prompt_type="text")
    assert page["total"] == 23 and len(page["rows"]) == 3
    assert web.list_records("prompts", prompt_status="disabled", prompt_type="text")["total"] == 1
    single, = web.list_records("prompts", "日出", prompt_type="single")["rows"]
    assert single["name"] == "日出1" and single["automatic_refs"] == 0 and single["manual_type"] == "single"
    multi, = web.list_records("prompts", prompt_type="multi")["rows"]
    assert multi["minimum_reference_images"] == 3 and multi["manual_type"] == "auto"
    with pytest.raises(ValueError, match="类型"):
        web.list_records("prompts", prompt_type="invalid")


@pytest.mark.parametrize("delete_in_chat", [False, True])
def test_local_manual_type_lifecycle(store, delete_in_chat):
    web, data, _, _ = store
    flags = dict(include_banana=True, include_gallery=True, show_restricted=False)

    def current():
        return web.detail("prompts", "头像")["version"]

    original = current()
    web.set_prompt_type("prompts", "头像", original, "single")
    with pytest.raises(ValueError, match="刷新"):
        web.set_prompt_type("prompts", "头像", original, "multi")
    with pytest.raises(ValueError, match="其他操作"):
        web.change("prompts", "delete", "头像", original, {})
    assert data.random_preset(0, **flags) is None
    assert data.random_preset(1, **flags) == ("头像", "人物头像")
    assert data.local_prompt_references() == {"头像": 1}
    web.set_prompt_enabled("prompts", "头像", current(), False)
    assert not data.local_prompt_references() and not data.resolve_presets("头像")
    assert data.random_preset(1, **flags) is None
    web.change("prompts", "save", "头像", current(), {"text": "风景"})
    web.set_prompt_enabled("prompts", "头像", current(), True)
    assert DataManager(data.data_file).resolve_presets("头像") == {"头像": ("风景", 1)}
    data.update_prompt("头像", "合并三张参考图")
    assert web.detail("prompts", "头像")["payload"]["command"] == "/+头像"
    web.set_prompt_type("prompts", "头像", current(), "auto")
    assert data.local_prompt_references() == {"头像": 3}
    web.set_prompt_type("prompts", "头像", current(), "single")
    if delete_in_chat:
        assert data.delete_prompt("头像")
    else:
        web.change("prompts", "delete", "头像", current(), {})
    data.add_prompt("头像", "风景")
    assert data.local_prompt_references() == {"头像": 0}
    assert web.detail("prompts", "头像")["payload"]["manual_type"] == "auto"
