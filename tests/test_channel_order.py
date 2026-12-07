"""渠道列表排序与插入顺序：分页、类型隔离、运行时顺序、并发及原子保存。"""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from gemini_drawer.core import endpoints
from gemini_drawer.core.channel_order import MAX_REQUEST_ORDER
from test_webui import store  # noqa: F401

URL = "https://example.com/v1/images/generations"


def channel(order=None, *, video=False, **extra):
    return {"url": URL, "key": "inline-test-key", "is_video": video,
            **({"request_order": order} if order is not None else {}), **extra}


def seed(store, channels):
    _, data, _, _ = store
    data.data["channels"] = channels
    data.save_data()


def orders(store):
    return {name: value.get("request_order") if isinstance(value, dict) else None
            for name, value in store[1].get_channels().items()}


def edit(web, name, payload):
    record = web.detail("channels", name)
    return web.change("channels", "save", name, record["version"], payload)


def test_new_channel_insert_shifts_same_type_and_runtime_matches_list(store, monkeypatch):
    web, data, keys, config = store
    seed(store, {"third": channel(3), "first": channel(1), "second": channel(2),
                 "default": channel(), "video": channel(2, video=True),
                 "disabled": channel(4, enabled=False, custom={"keep": True})})
    keys.add_keys(["second-extra-key"], "second")
    before_keys, before_config = keys.keys_file.read_bytes(), config.read_bytes()
    result = web.change("channels", "save", "new", "", channel(2))
    assert orders(store) == {"third": 4, "first": 1, "second": 3, "default": None,
                            "video": 2, "disabled": 5, "new": 2}
    assert "3 个渠道" in result["message"]
    image_rows = web.list_records("channels", media_type="image")["rows"]
    assert [row["id"] for row in image_rows] == ["first", "new", "second", "third", "disabled", "default"]
    monkeypatch.setattr(endpoints, "data_manager", data)
    monkeypatch.setattr(endpoints, "key_manager", keys)
    assert [item["type"] for item in endpoints.build_drawing_endpoints()] == [
        "custom_first", "custom_new", "custom_second", "custom_second", "custom_third", "custom_default",
    ]
    assert data.get_channels()["disabled"]["custom"] == {"keep": True}
    assert keys.keys_file.read_bytes() == before_keys and config.read_bytes() == before_config
    assert json.loads(data.data_file.read_text())["channels"] == data.get_channels()


@pytest.mark.parametrize(("name", "target", "expected"), [
    ("d", 2, {"a": 1, "b": 3, "c": 4, "d": 2}),
    ("a", 3, {"a": 3, "b": 1, "c": 2, "d": 4}),
    ("b", 2, {"a": 1, "b": 2, "c": 3, "d": 4}),
    ("c", None, {"a": 1, "b": 2, "c": None, "d": 3}),
    ("b", 10, {"a": 1, "b": 10, "c": 2, "d": 3}),
])
def test_existing_channel_moves_or_clears_without_manual_renumbering(store, name, target, expected):
    web, *_ = store
    seed(store, {name: channel(i) for i, name in enumerate("abcd", 1)})
    edit(web, name, {"request_order": target})
    assert orders(store) == expected


def test_repeated_save_and_unrelated_edit_do_not_move_other_channels(store):
    web, data, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(3)})
    initial = deepcopy(data.get_channels())
    for _ in range(2):
        result = edit(web, "b", {"request_order": 2, "model": "updated"})
        assert result["message"] == "已保存"
    edit(web, "b", {"timeout": 100})
    assert orders(store) == {"a": 1, "b": 2, "c": 3}
    assert data.get_channels()["a"] == initial["a"]
    assert data.get_channels()["c"] == initial["c"]


def test_default_channel_can_be_inserted_and_new_default_does_not_shift_peers(store):
    web, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(3), "default": channel()})
    edit(web, "default", {"request_order": 2})
    assert orders(store) == {"a": 1, "b": 3, "c": 4, "default": 2}
    web.change("channels", "save", "new-default", "", channel())
    assert orders(store) == {"a": 1, "b": 3, "c": 4, "default": 2, "new-default": None}


def test_video_insert_does_not_move_images_and_type_change_repositions_both_groups(store):
    web, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(3),
                 "v1": channel(1, video=True), "v2": channel(2, video=True)})
    web.change("channels", "save", "vnew", "", channel(2, video=True))
    assert orders(store) == {"a": 1, "b": 2, "c": 3, "v1": 1, "v2": 3, "vnew": 2}
    edit(web, "b", {"is_video": True})
    assert orders(store) == {"a": 1, "b": 2, "c": 2, "v1": 1, "v2": 4, "vnew": 3}
    assert [row["id"] for row in web.list_records("channels", media_type="video")["rows"]] == ["v1", "b", "vnew", "v2"]


def test_delete_compacts_only_same_media_group(store):
    web, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(3), "video": channel(3, video=True)})
    detail = web.detail("channels", "b")
    web.change("channels", "delete", "b", detail["version"], {})
    assert orders(store) == {"a": 1, "c": 2, "video": 3}


def test_sparse_order_insert_shifts_all_later_explicit_orders(store):
    web, *_ = store
    seed(store, {"a": channel(1), "b": channel(5), "c": channel(9), "default": channel()})
    web.change("channels", "save", "new", "", channel(2))
    assert orders(store) == {"a": 1, "b": 6, "c": 10, "default": None, "new": 2}


def test_list_sorts_before_pagination_and_preserves_ties_and_defaults(store):
    web, *_ = store
    seed(store, {"default-first": channel(),
                 **{f"image-{i:02}": channel(i) for i in range(45, 0, -1)},
                 "video": channel(1, video=True), "tie": channel(2),
                 "default-last": "https://example.com/v1/images/generations:sk-legacy-key"})
    first = web.list_records("channels", media_type="image")
    assert [row["id"] for row in first["rows"][:4]] == ["image-01", "image-02", "tie", "image-03"]
    middle = web.list_records("channels", search="image-", media_type="image", page=2)
    assert [row["request_order"] for row in middle["rows"]] == list(range(21, 41))
    last = web.list_records("channels", media_type="image", page=3)
    assert [row["id"] for row in last["rows"][-2:]] == ["default-first", "default-last"]
    all_rows = web.list_records("channels")["rows"]
    assert [(row["id"], row["request_order"]) for row in all_rows[:3]] == [("image-01", 1), ("video", 1), ("image-02", 2)]


@pytest.mark.parametrize("invalid", [True, 0, -1, "2", 1.5, MAX_REQUEST_ORDER + 1])
def test_legacy_invalid_order_sorts_with_defaults_and_does_not_shift(store, invalid):
    web, *_ = store
    seed(store, {"invalid": channel(invalid), "default": channel(), "ordered": channel(2)})
    web.change("channels", "save", "new", "", channel(1))
    rows = web.list_records("channels")["rows"]
    assert [row["id"] for row in rows] == ["new", "ordered", "invalid", "default"]
    assert rows[2]["request_order"] is None
    assert orders(store)["invalid"] == invalid


def test_duplicate_legacy_orders_are_shifted_stably_and_old_slot_is_not_closed_twice(store):
    web, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "duplicate": channel(2), "c": channel(3)})
    edit(web, "b", {"request_order": 1})
    assert orders(store) == {"a": 2, "b": 1, "duplicate": 3, "c": 4}
    web.change("channels", "save", "new", "", channel(3))
    assert [row["id"] for row in web.list_records("channels")["rows"]] == ["b", "a", "new", "duplicate", "c"]


def test_overflow_or_validation_failure_does_not_partially_reorder(store):
    web, data, *_ = store
    seed(store, {"a": channel(2), "b": channel(MAX_REQUEST_ORDER)})
    before, memory = data.data_file.read_bytes(), deepcopy(data.data)
    with pytest.raises(ValueError, match="上限"):
        web.change("channels", "save", "new", "", channel(2))
    assert data.data_file.read_bytes() == before and data.data == memory
    with pytest.raises(ValueError, match="协议"):
        web.change("channels", "save", "bad", "", channel(2, protocol="invalid"))
    assert data.data_file.read_bytes() == before and data.data == memory


def test_moving_existing_maximum_order_reuses_the_freed_slot(store):
    web, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(MAX_REQUEST_ORDER)})
    edit(web, "c", {"request_order": 2})
    assert orders(store) == {"a": 1, "b": 3, "c": 2}


def test_shifted_channel_rejects_old_editor_version(store):
    web, data, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(3)})
    old = web.detail("channels", "b")
    web.change("channels", "save", "new", "", channel(2))
    before = data.data_file.read_bytes()
    with pytest.raises(ValueError, match="其他操作"):
        web.change("channels", "save", "b", old["version"], {"model": "stale", "request_order": 2})
    assert data.data_file.read_bytes() == before


def test_write_failure_leaves_disk_and_memory_unchanged(store, monkeypatch):
    web, data, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(3)})
    before, memory = data.data_file.read_bytes(), deepcopy(data.data)
    def fail():
        raise PermissionError("read only")
    monkeypatch.setattr(data, "save_data", fail)
    with pytest.raises(PermissionError):
        web.change("channels", "save", "new", "", channel(2))
    assert data.data_file.read_bytes() == before and data.data == memory
    assert data.get_channels() == memory["channels"]


def test_concurrent_inserts_use_latest_order_and_commit_one_complete_snapshot_each(store):
    web, data, *_ = store
    seed(store, {"a": channel(1), "b": channel(2), "c": channel(3)})
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: web.change("channels", "save", f"new-{i}", "", channel(2)), range(10)))
    values = orders(store)
    assert sorted(values.values()) == list(range(1, 14))
    assert (values["a"], values["b"], values["c"]) == (1, 12, 13)
    assert json.loads(data.data_file.read_text())["channels"] == data.get_channels()
