"""插件管理页面的数据接口：JSON 配置和只读绘图历史，不进入 TOML 配置流程。"""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlsplit

import json

from .channel_url import (
    KIND_UNKNOWN,
    ChannelUrlError,
    classify_channel_url,
    parse_channel_url,
)
from .image_size import normalize_image_size
from .endpoints import _channel_fields, _make_endpoint, available_keys
from .channel_order import MAX_REQUEST_ORDER, channel_order_key, reposition_channel, request_order
from .managers import DataManager, KeyManager, key_channel
from .history import DrawingHistoryStore
from .prompt_references import effective_refs, manual_type, minimum_reference_images, preset_command, reference_key, reference_type
from .protocols import IMAGE_PROTOCOLS, VIDEO_PROTOCOLS, normalize_protocol


def _digest(value: Any) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _key_id(key: Dict[str, Any], index: int) -> str:
    # 同一个密钥可能属于多个渠道，甚至有历史重复条目；每一条都必须单独呈现。
    # 数组发生增删后旧位置会失效，版本校验会要求重新打开，避免改错 Key。
    return _digest([key.get("value", ""), key.get("type", ""), index])


def _version(kind: str, value: Any) -> str:
    if kind == "keys":
        # 使用统计、自动禁用状态在绘图时会改变，不让这些字段阻断配置编辑。
        value = {field: value.get(field) for field in ("value", "type", "max_errors")}
    return _digest(value)


def _classification(data: dict, kind: str, name: str, entry: dict | str) -> dict:
    if kind == "prompts":
        automatic = minimum_reference_images(entry)
    elif kind == "gallery":
        automatic = entry["refs"]
    else:
        automatic = minimum_reference_images(entry["content"])
    mode = manual_type(data, kind, name, entry)
    return {"automatic_refs": automatic, "manual_type": mode,
            "minimum_reference_images": effective_refs(automatic, mode)}


def _record_version(data: dict, kind: str, name: str, entry) -> str:
    if kind in ("prompts", "gallery", "banana"):
        return _digest([entry, manual_type(data, kind, name, entry)])
    return _version(kind, entry)


def _masked(value: str) -> str:
    return value[:4] + "••••" + value[-4:] if len(value) > 12 else "••••••••"


def _channel(info: Any) -> Dict[str, Any]:
    if isinstance(info, dict):
        return deepcopy(info)
    if isinstance(info, str):
        # 兼容旧的 URL:Key，同时避免把 URL 里的端口误当密钥。
        url, _, tail = info.rpartition(":")
        if tail.startswith("sk-") or (len(tail) >= 10 and "/" not in tail and tail not in {"generateContent", "streamGenerateContent"}):
            return {"url": url, "key": tail}
        return {"url": info}
    raise ValueError("渠道记录格式不正确，请检查 data.json。")


def _read(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.exists():
        return deepcopy(default)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取 {path.name}，请检查文件权限与 JSON 格式；未保存任何修改。") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 的根节点必须是对象。")
    return value


class DrawerWebUI:
    def __init__(self, data: DataManager, keys: KeyManager):
        self.data = data
        self.keys = keys

    def _history(self) -> DrawingHistoryStore:
        if self.data.data_dir is None:
            raise ValueError("插件数据目录尚未初始化。")
        return DrawingHistoryStore(self.data.data_dir / "drawing_history.sqlite3")

    def _snapshot(self) -> tuple[Dict[str, Any], Dict[str, Any]]:
        data = _read(self.data.data_file, {"channels": {}, "prompts": {}})
        keys = _read(self.keys.keys_file, {"keys": [], "current_index": 0})
        if any(not isinstance(data.get(field, {}), dict) for field in ("channels", "prompts")):
            raise ValueError("data.json 的 channels 和 prompts 必须是对象。")
        flags = ("disabled_prompts", "disabled_banana", "disabled_gallery",
                 "prompts_reference_types", "banana_reference_types", "gallery_reference_types")
        if any(not isinstance(data.get(field, {}), dict) for field in flags):
            raise ValueError("data.json 的提示词开关和分类配置必须是对象。")
        if not isinstance(keys.get("keys", []), list) or any(
            not isinstance(key, dict) or not isinstance(key.get("value"), str)
            for key in keys.get("keys", [])
        ):
            raise ValueError("keys.json 的 keys 必须是 Key 对象数组。")
        return data, keys

    def channel_test_endpoint(self, record_id: str, version: str) -> tuple[dict, bool]:
        """固定已保存配置，只选此渠道的首个可用 Key；不改变启用状态。"""
        with self.data.lock, self.keys.lock:
            data, keys = self._snapshot()
            raw = data.get("channels", {}).get(record_id)
            if raw is None:
                raise ValueError("渠道已删除或不存在，请刷新列表。")
            if not version or _version("channels", raw) != version:
                raise ValueError("渠道已被其他操作修改，请刷新列表后重新测试。")
            fields = _channel_fields(_channel(raw))
            if not fields.url:
                raise ValueError("请先保存渠道 API 地址。")
            pair = next(available_keys({record_id: fields}, keys.get("keys", [])), None)
            if pair is None:
                raise ValueError("此渠道没有可用 Key，请先添加或启用一个 Key。")
            return _make_endpoint(record_id, pair[1], fields), fields.is_video

    @staticmethod
    def _collection(kind: str, data: Dict[str, Any], keys: Dict[str, Any]) -> Dict[str, Any]:
        if kind == "keys":
            return {_key_id(key, index): key for index, key in enumerate(keys.get("keys", []))}
        if kind in {"channels", "prompts"}:
            return data.get(kind, {})
        raise ValueError("不支持的数据类型。")

    def _include_counts(self, result: dict) -> dict:
        # 其他配置损坏时仍然可以查询绘图历史和统计。
        try:
            with self.data.lock, self.keys.lock:
                result["counts"].update(self._counts(*self._snapshot()))
        except (OSError, ValueError):
            pass
        return result

    def statistics(self, period: str) -> dict:
        return self._include_counts(self._history().statistics(period))

    def list_records(self, kind: str, search: str = "", page: int = 1,
                     channel: str = "", unassigned: bool = False, media_type: str = "all",
                     status: str = "all", prompt_status: str = "all", prompt_type: str = "all") -> Dict[str, Any]:
        if kind == "history":
            return self._include_counts(self._history().list_records(search, page, status))
        if prompt_status not in ("all", "enabled", "disabled"):
            raise ValueError("提示词状态只支持全部、已启用或已禁用。")
        if media_type not in ("all", "image", "video"):
            raise ValueError("渠道类型只支持全部、图片或视频。")
        if type(page) is not int or page < 1:
            raise ValueError("页码必须是正整数。")
        if kind == "prompts":
            return self._list_prompts(search, page, prompt_status, prompt_type)
        if kind == "banana":
            return self._list_banana(search, page, prompt_status, prompt_type)
        if kind == "gallery":
            return self._list_gallery(search, page, prompt_status, prompt_type)
        with self.data.lock, self.keys.lock:
            data, keys = self._snapshot()
            key_rows = [
                {"id": record_id, "version": _version("keys", raw), "name": _masked(raw["value"]),
                 "channel": key_channel(raw), "status": raw.get("status", "active"),
                 "error_count": raw.get("error_count", 0), "max_errors": raw.get("max_errors", 5),
                 "last_used": raw.get("last_used")}
                for record_id, raw in self._collection("keys", data, keys).items()
            ]
            managed = {(key_channel(k), k["value"]) for k in keys.get("keys", [])}
            grouped_keys: Dict[str, list] = {}
            for row in key_rows:
                grouped_keys.setdefault(row["channel"], []).append(row)
            if kind == "keys":
                rows = [row for row in key_rows
                        if (not channel or row["channel"] == channel)
                        and (not unassigned or row["channel"] not in data.get("channels", {}))
                        and search.casefold() in json.dumps(row, ensure_ascii=False).casefold()]
                return self._page(rows, page, data, keys)
            rows = []
            for name, raw in self._collection(kind, data, keys).items():
                row = {"id": name, "version": _version(kind, raw)}
                info = _channel(raw)
                if media_type != "all" and bool(info.get("is_video", False)) != (media_type == "video"):
                    continue
                row.update(request_order=request_order(info), name=name, model=info.get("model", ""), enabled=info.get("enabled", True),
                           is_video=info.get("is_video", False), protocol=info.get("protocol", "auto"))
                if not row["is_video"] and (image_size := normalize_image_size(info.get("image_size"))):
                    row["image_size"] = image_size
                url = str(info.get("url", ""))
                parsed = urlsplit(url)
                row["url"] = f"{parsed.scheme}://{parsed.netloc.rsplit('@', 1)[-1]}{parsed.path}" if parsed.scheme else ""
                channel_keys = grouped_keys.get(name, [])
                row.update(keys=channel_keys[:5], key_count=len(channel_keys),
                           key_pages=max(1, (len(channel_keys) + 19) // 20),
                           has_inline_key=bool(info.get("key")),
                           duplicate_inline_key=(name, info.get("key")) in managed)
                haystack = json.dumps({**row, "keys": grouped_keys.get(name, [])}, ensure_ascii=False)
                if search.casefold() in haystack.casefold():
                    rows.append(row)
            rows.sort(key=channel_order_key)
            result = self._page(rows, page, data, keys)
            orphan_keys = [row for row in key_rows if row["channel"] not in data.get("channels", {})
                           and search.casefold() in json.dumps(row, ensure_ascii=False).casefold()]
            result["unassigned"] = self._page(orphan_keys, 1, data, keys)
            return result

    def _page(self, rows: list, page: int, data: Dict[str, Any], keys: Dict[str, Any]) -> Dict[str, Any]:
        total = len(rows)
        page = min(page, max(1, (total + 19) // 20))
        counts = self._counts(data, keys)
        try:
            counts["history"] = self._history().count()
        except (OSError, ValueError):
            # 记录损坏不阻断渠道、Key 和提示词管理，切换记录页时显示具体错误。
            pass
        return {"rows": rows[(page - 1) * 20:page * 20], "total": total, "page": page,
                    "pages": max(1, (total + 19) // 20),
                    "counts": counts}

    def _counts(self, data: Dict[str, Any], keys: Dict[str, Any]) -> Dict[str, int]:
        return {"channels": len(data.get("channels", {})), "prompts": len(data.get("prompts", {})),
                "keys": len(keys.get("keys", [])),
                "gallery": self.data.gallery.count(),
                "banana": self.data.count_banana_entries(show_restricted=True)}

    def _list_prompts(self, search: str, page: int, status: str, prompt_type: str) -> Dict[str, Any]:
        if prompt_type not in ("all", "text", "single", "multi"):
            raise ValueError("本地提示词类型只支持全部、文生图、单图或多图。")
        with self.data.lock, self.keys.lock:
            data, keys = self._snapshot()
        prompts = data.get("prompts", {})
        disabled = data.get("disabled_prompts", {})
        keyword = search.casefold()
        names = []
        for name, content in prompts.items():
            if status != "all" and (name in disabled) != (status == "disabled"):
                continue
            if keyword and keyword not in f"{name} {content}".casefold():
                continue
            if prompt_type != "all":
                if not isinstance(content, str):
                    continue
                refs = _classification(data, "prompts", name, content)["minimum_reference_images"]
                if reference_type(refs) != prompt_type:
                    continue
            names.append(name)
        result = self._page(names, page, data, keys)
        rows = []
        for name in result["rows"]:
            content = prompts[name]
            if isinstance(content, str):
                text = content
                classification = _classification(data, "prompts", name, content)
            else:
                text = json.dumps(content, ensure_ascii=False)
                classification = {"minimum_reference_images": None}
            rows.append({"id": name, "name": name, "version": _record_version(data, "prompts", name, content),
                         "preview": text[:160], "length": len(text), "enabled": name not in disabled,
                         **classification})
        result["rows"] = rows
        return result

    def _list_gallery(self, search: str, page: int, status: str, prompt_type: str) -> Dict[str, Any]:
        with self.data.lock, self.keys.lock:
            data, keys = self._snapshot()
        # 全文检索与分类筛选使用同一份设置，扫描时不占用渠道和 Key 的锁。
        disabled = data.get("disabled_gallery", {})
        names = self.data.gallery.search(search, prompt_type, data.get("gallery_reference_types", {}))
        if status != "all":
            names = [name for name in names if (name in disabled) == (status == "disabled")]
        result = self._page(names, page, data, keys)
        entries = self.data.gallery.get_page(result["rows"])
        rows = []
        for name in result["rows"]:
            entry = entries.get(name)
            if entry:
                rows.append({"id": name, "name": name, "version": _record_version(data, "gallery", name, entry),
                             "section_title": f"{entry['section_title']} · {entry['source_title']}",
                             "preview": entry["content"][:160], "length": len(entry["content"]),
                             "enabled": name not in disabled, "restricted": bool(entry["restricted"]),
                             "ready": bool(entry["ready"]), **_classification(data, "gallery", name, entry)})
        result["rows"] = rows
        result["gallery"] = {"synced_at": self.data.gallery.synced_at()}
        return result

    def _list_banana(self, search: str, page: int, status: str, prompt_type: str) -> Dict[str, Any]:
        if prompt_type not in ("all", "text", "single", "multi"):
            raise ValueError("大香蕉词库类型只支持全部、文生图、单图或多图。")
        # 在完整词库上分配别名，避免分类后同名词条重新编号。正文识别在锁外执行。
        with self.data.lock, self.keys.lock:
            data, keys = self._snapshot()
            banana, entries = self._banana_entries()
            aliases = self.data.get_banana_prompt_aliases(show_restricted=True, include_disabled=True)
        disabled = data.get("disabled_banana", {})
        keyword = search.casefold()
        names = []
        for name, entry in entries.items():
            if status != "all" and (status == "disabled") != (name in disabled):
                continue
            if keyword and keyword not in f"{aliases[name]} {name} {json.dumps(entry, ensure_ascii=False)}".casefold():
                continue
            if prompt_type != "all":
                refs = _classification(data, "banana", name, entry)["minimum_reference_images"]
                if prompt_type != reference_type(refs):
                    continue
            names.append(name)
        result = self._page(names, page, data, keys)
        rows = []
        for name in result["rows"]:
            entry = entries[name]
            content = entry["content"]
            rows.append({"id": name, "name": aliases[name], "version": _record_version(data, "banana", name, entry),
                         "enabled": name not in disabled, **_classification(data, "banana", name, entry),
                         "section_title": entry.get("section_title") or "未分类",
                         "preview": content[:160], "length": len(content),
                         "restricted": bool(entry.get("restricted", False))})
        result["rows"] = rows
        result["banana"] = {"synced_at": str(banana.get("synced_at") or "尚未同步"),
                            "remote_last_updated": str(banana.get("remote_last_updated") or "未知"),
                            "readonly": True}
        return result

    def _banana_entries(self) -> tuple[Dict[str, Any], Dict[str, Any]]:
        banana = _read(self.data.banana_file, {"schema_version": 1, "prompts": {}})
        raw_entries = banana.get("prompts", {})
        if not isinstance(raw_entries, dict):
            raise ValueError("banana_prompts.json 的 prompts 必须是对象。")
        entries = {}
        for name, raw in raw_entries.items():
            entry = {"content": raw} if isinstance(raw, str) else raw
            if isinstance(entry, dict) and isinstance(entry.get("content"), str) and entry["content"].strip():
                entries[name] = entry
        return banana, entries

    def detail(self, kind: str, record_id: str) -> Dict[str, Any]:
        if kind == "history":
            return self._history().detail(record_id)
        with self.data.lock, self.keys.lock:
            if kind in ("gallery", "banana"):
                if kind == "gallery":
                    entry = self.data.gallery.get(record_id)
                    alias = record_id
                else:
                    entry = self._banana_entries()[1].get(record_id)
                    alias = self.data.get_banana_prompt_aliases(show_restricted=True, include_disabled=True).get(record_id)
                if not entry or not alias:
                    raise ValueError("词条已更新或不存在，请刷新词库列表。")
                content = entry["content"]
                classification = _classification(self.data._load_data(), kind, record_id, entry)
                command = preset_command(alias, classification["minimum_reference_images"])
                result = {"id": record_id, "readonly": True,
                          "payload": {"text": content, "source_title": entry.get("source_title") or record_id,
                                      "command": command, **classification,
                                      "section_title": entry.get("section_title") or "未分类",
                                      "prompt_id": str(entry.get("prompt_id") or ""),
                                      "restricted": bool(entry.get("restricted", False))}}
                if len(json.dumps(result, ensure_ascii=False).encode()) > 400000:
                    raise ValueError("该词条超过页面查看大小限制，请直接查看 banana_prompts.json。")
                return result
            data, keys = self._snapshot()
            collection = self._collection(kind, data, keys)
            if record_id not in collection:
                raise ValueError("记录已删除，请刷新列表。")
            raw = collection[record_id]
            if kind == "channels":
                payload = _channel(raw)
                has_key = bool(payload.pop("key", ""))
                payload["key"] = ""
            elif kind == "keys":
                payload = {"type": key_channel(raw), "status": raw.get("status", "active"),
                           "max_errors": raw.get("max_errors", 5), "value": ""}
                has_key = True
            else:
                if not isinstance(raw, str):
                    raise ValueError("该提示词不是文本，请先检查 data.json 中的记录格式。")
                classification = _classification(data, kind, record_id, raw)
                command = preset_command(record_id, classification["minimum_reference_images"])
                payload = {"text": raw, "command": command, **classification}
                has_key = False
            result = {"id": record_id, "version": _record_version(data, kind, record_id, raw), "payload": payload,
                      "has_key": has_key}
            if len(json.dumps(result, ensure_ascii=False).encode()) > 50000:
                raise ValueError("该记录超过页面单次编辑大小限制，请直接编辑 JSON 文件。")
            return result

    def _save_data(self, data: Dict[str, Any]) -> None:
        previous_data = self.data.data
        self.data.data = data
        try:
            self.data.save_data()
        except BaseException:
            self.data.data = previous_data
            raise

    def _checked_prompt(self, data: dict, kind: str, record_id: str, version: str):
        if kind == "gallery":
            entry = self.data.gallery.get(record_id)
        else:
            entries = self._banana_entries()[1] if kind == "banana" else data.get("prompts", {})
            entry = entries.get(record_id)
        if entry is None or _record_version(data, kind, record_id, entry) != version:
            raise ValueError("词条或分类已修改，请刷新后重试。")
        return entry

    def set_prompt_type(self, kind: str, record_id: str, version: str, prompt_type: str) -> dict:
        labels = {"text": "文生图", "single": "单图", "multi": "多图"}
        if kind not in ("prompts", "gallery", "banana") or prompt_type not in ("auto", *labels):
            raise ValueError("请选择提示词和有效的参考图类型。")
        with self.data.lock, self.keys.lock:
            data, _ = self._snapshot()
            entry = self._checked_prompt(data, kind, record_id, version)
            if kind == "prompts" and not isinstance(entry, str):
                raise ValueError("该提示词不是文本，请先检查 data.json 中的记录格式。")
            key = reference_key(kind, record_id, entry)
            overrides = data.setdefault(f"{kind}_reference_types", {})
            if prompt_type == "auto":
                overrides.pop(key, None)
                message = "已恢复自动识别"
            else:
                overrides[key] = prompt_type
                message = f"已手动设为{labels[prompt_type]}"
                if kind != "prompts":
                    message += "，更新词库后保留"
            self._save_data(data)
            return {"id": record_id, "message": message}

    def set_prompt_enabled(self, kind: str, record_id: str, version: str, enabled: bool) -> Dict[str, Any]:
        if kind not in ("prompts", "banana", "gallery") or type(enabled) is not bool:
            raise ValueError("请选择提示词及有效的启用状态。")
        with self.data.lock, self.keys.lock:
            data, _ = self._snapshot()
            self._checked_prompt(data, kind, record_id, version)
            disabled = data.setdefault(f"disabled_{kind}", {})
            if enabled:
                disabled.pop(record_id, None)
            else:
                disabled[record_id] = True
            self._save_data(data)
            return {"id": record_id, "message": "已启用提示词" if enabled else "已禁用提示词"}

    def change(self, kind: str, operation: str, record_id: str, version: str,
               payload: Dict[str, Any]) -> Dict[str, Any]:
        if kind == "history":
            raise ValueError("绘图记录只读，不能新增、修改或删除。")
        if kind == "banana":
            raise ValueError("大香蕉词库只读，不能新增、修改或删除词条；请使用更新词库按钮同步。")
        if operation not in {"save", "delete", "reset"}:
            raise ValueError("不支持的操作。")
        if not isinstance(payload, dict):
            raise ValueError("记录内容必须是对象。")
        with self.data.lock, self.keys.lock:
            data, keys = self._snapshot()
            collection = self._collection(kind, data, keys)
            old = collection.get(record_id)
            exists = record_id in collection
            if version:
                if not exists or _record_version(data, kind, record_id, old) != version:
                    raise ValueError("记录已被其他操作修改或删除，请重新打开记录后再保存；你的输入仍保留在页面。")
            elif operation != "save" or exists:
                raise ValueError("该记录已存在，请刷新列表后编辑。")

            reordered = 0
            if operation == "delete":
                if kind == "channels":
                    reordered = reposition_channel(collection, record_id, None)
                if kind == "prompts":
                    data.get("disabled_prompts", {}).pop(record_id, None)
                    data.get("prompts_reference_types", {}).pop(record_id, None)
                del collection[record_id]
            elif operation == "reset":
                if kind != "keys":
                    raise ValueError("只有 Key 支持重置。")
                collection[record_id] = {**old, "status": "active", "error_count": 0}
            elif kind == "prompts":
                if not exists:
                    self._name(record_id)
                text = payload.get("text")
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("请输入提示词内容。")
                collection[record_id] = text
            elif kind == "channels":
                if not exists:
                    self._name(record_id)
                info = self._validate_channel(old, payload)
                reordered = reposition_channel(collection, record_id, info)
                collection[record_id] = info
            else:
                new_key = self._validate_key(old, payload, data)
                identity_changed = old is None or (old.get("value"), key_channel(old)) != (new_key["value"], new_key["type"])
                if identity_changed and any(
                    (key["value"], key_channel(key)) == (new_key["value"], new_key["type"])
                    for key_id, key in collection.items() if key_id != record_id
                ):
                    raise ValueError("该 Key 已存在，请编辑现有记录。")
                # 编辑 Key 时保留原数组顺序，不改变轮换优先级。
                ordered = []
                saved_index = len(keys.get("keys", []))
                for index, key in enumerate(keys.get("keys", [])):
                    if exists and _key_id(key, index) == record_id:
                        ordered.append(new_key)
                        saved_index = index
                    else:
                        ordered.append(key)
                if not exists:
                    ordered.append(new_key)
                keys["keys"] = ordered
                record_id = _key_id(new_key, saved_index)

            if kind == "keys":
                if operation != "save":
                    keys["keys"] = list(collection.values())
                self.keys.config = keys
                self.keys.save_config(keys)
            else:
                data[kind] = collection
                self._save_data(data)
            message = "已删除" if operation == "delete" else "已重置" if operation == "reset" else "已保存"
            if reordered:
                message += f"，已自动调整 {reordered} 个渠道的请求顺序"
            return {"id": record_id, "message": message}

    @staticmethod
    def _name(name: str) -> None:
        if not name.strip() or name != name.strip() or len(name) > 120 or any(char.isspace() for char in name):
            raise ValueError("名称需要 1–120 个字符，不能包含空白字符。")

    @staticmethod
    def _validate_channel(old: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
        info = _channel(old) if old is not None else {}
        patch = deepcopy(payload)
        clear_key = patch.pop("clear_key", False)
        key = patch.pop("key", "")
        if type(clear_key) is not bool or not isinstance(key, str):
            raise ValueError("内联 Key 必须是文本，清除 Key 必须是开关值。")
        info.update(patch)
        if clear_key:
            info.pop("key", None)
        elif key:
            info["key"] = key.strip()
        url = info.get("url", "")
        if not isinstance(url, str):
            raise ValueError("API 地址必须是文本。")
        # 与 /添加渠道 命令共用同一份 URL 校验，避免两套规则漂移（P1-10）
        try:
            parse_channel_url(url)
        except ChannelUrlError as exc:
            raise ValueError(str(exc)) from exc
        info["url"] = url.strip()
        for field in ("enabled", "is_video", "stream"):
            if field in info and type(info[field]) is not bool:
                raise ValueError(f"{field} 必须是开关值。")
        for field in ("model", "protocol", "response_format"):
            if field in info and not isinstance(info[field], str):
                raise ValueError(f"{field} 必须是文本。")
            if field in info and not info[field].strip():
                info.pop(field)
        if "timeout" in info:
            timeout = info["timeout"]
            if timeout is None or timeout == "":
                info.pop("timeout")
            elif type(timeout) not in (int, float) or not 0 < timeout <= 86400:
                raise ValueError("等待上限必须是大于 0 且不超过 86400 的秒数，留空使用协议默认值。")
        if "request_order" in info:
            order = info["request_order"]
            if order is None or order == "":
                info.pop("request_order")
            elif type(order) is not int or not 1 <= order <= MAX_REQUEST_ORDER:
                raise ValueError("请求顺序必须是 1–2147483647 的整数，留空使用默认顺序。")
        if "protocol" in info:
            protocol = normalize_protocol(info["protocol"])
            choices = VIDEO_PROTOCOLS if info.get("is_video", False) else IMAGE_PROTOCOLS
            if protocol not in choices:
                raise ValueError("所选协议与图片/视频渠道类型不匹配。")
            info["protocol"] = protocol
        if "image_size" in info:
            value = info.pop("image_size")
            if value is not None and not (isinstance(value, str) and not value.strip()):
                size = normalize_image_size(value)
                if not size:
                    raise ValueError("图片分辨率只支持 1K、2K 或 4K，留空使用渠道默认。")
                if info.get("is_video"):
                    raise ValueError("图片分辨率仅适用于图片渠道。")
                info["image_size"] = size
        if info.get("response_format") not in {None, "url", "b64_json"}:
            raise ValueError("返回格式只支持 url 或 b64_json。")
        # 与 /添加渠道 共用同一套 URL 分类：本次提交带了 URL、却无法识别渠道类型、
        # 又没显式指定协议时拒绝保存，否则绘图管线只会跳过这条记录（P1-10 / F10）。
        if "url" in patch and classify_channel_url(info["url"]) == KIND_UNKNOWN and "protocol" not in info:
            raise ValueError(
                "无法从 URL 识别渠道类型，请在协议字段中显式指定（可选值与 /渠道设置协议 相同）。"
            )
        return info

    @staticmethod
    def _validate_key(old: Any, payload: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
        if set(payload) - {"value", "type", "status", "max_errors"}:
            raise ValueError("Key 使用统计只能通过重置操作修改。")
        info = deepcopy(old) if old is not None else {"status": "active", "error_count": 0, "last_used": None, "max_errors": 5}
        if old is not None:
            info["type"] = key_channel(old)
        patch = deepcopy(payload)
        if not patch.get("value"):
            patch.pop("value", None)
        info.update(patch)
        if not isinstance(info.get("value"), str) or not info["value"].strip():
            raise ValueError("请输入 Key。")
        info["value"] = info["value"].strip()
        channel = info.get("type")
        if not isinstance(channel, str) or not channel.strip():
            raise ValueError("请输入 Key 所属渠道。")
        # 已删除渠道的存量 Key 允许编辑或删除；新归属必须是现有渠道。
        if channel not in data.get("channels", {}) and (old is None or channel != key_channel(old)):
            raise ValueError("所属渠道不存在，请先添加渠道。")
        if info.get("status") not in {"active", "disabled"}:
            raise ValueError("Key 状态只能是 active 或 disabled。")
        limit = info.get("max_errors", 5)
        if type(limit) is not int or (limit != -1 and limit < 1):
            raise ValueError("错误上限应为正整数；-1 表示永不自动禁用。")
        return info
