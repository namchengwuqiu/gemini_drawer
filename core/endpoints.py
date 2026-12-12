"""
Gemini Drawer 端点构建

把"渠道配置（data.json 的 channels）"与"渠道 Key（keys.json）"组合成
一批可依次尝试的端点。绘图与视频各有一份构建规则，区别只在于取
is_video=False 还是 is_video=True 的渠道。

Key 有两个来源，都要兼容：
1. 渠道条目里直接写的 key（早期版本的数据格式）
2. KeyManager 管理的、按渠道名归类的 Key（当前推荐用法，支持多 Key 轮换与健康度统计）
"""
from __future__ import annotations

from typing import Any, Dict, Iterator, List, NamedTuple, Optional

from .image_size import normalize_image_size
from .channel_order import channel_order_key
from .managers import data_manager, key_channel, key_manager
from .protocols import normalize_protocol
from ..providers.base import Endpoint


class ChannelFields(NamedTuple):
    """data.json 里一个渠道条目归一化后的字段。"""
    url: str
    key: str
    model: Optional[str]
    enabled: bool
    is_video: bool
    stream: bool
    response_format: Optional[str]
    protocol: Optional[str]
    timeout: Optional[float] = None
    image_size: Optional[str] = None


def _optional_str(value: Any) -> Optional[str]:
    return (str(value).strip() or None) if value else None


def _channel_fields(channel_info: Any) -> ChannelFields:
    """把渠道条目 normalize 成 ChannelFields。

    早期版本允许渠道值是 "URL:KEY" 这样的字符串，这里一并兼容。
    protocol 在这里就归一成规范 id，非法值当作未设置（回退自动识别）。
    """
    if isinstance(channel_info, dict):
        return ChannelFields(
            url=channel_info.get("url") or "",
            key=channel_info.get("key") or "",
            model=channel_info.get("model"),
            enabled=bool(channel_info.get("enabled", True)),
            is_video=bool(channel_info.get("is_video", False)),
            stream=bool(channel_info.get("stream", False)),
            response_format=_optional_str(channel_info.get("response_format")),
            protocol=normalize_protocol(channel_info.get("protocol")),
            timeout=Endpoint.normalize_timeout(channel_info.get("timeout")),
            image_size=normalize_image_size(channel_info.get("image_size")),
        )

    if isinstance(channel_info, str) and ":" in channel_info:
        url, key = channel_info.rsplit(":", 1)
        return ChannelFields(url, key, None, True, False, False, None, None)

    return ChannelFields("", "", None, True, False, False, None, None)


def available_keys(
    channels: Dict[str, ChannelFields], keys: List[Dict[str, Any]]
) -> Iterator[tuple[str, str]]:
    """先内联、后托管。同渠道同值只取一次，任何托管禁用记录均优先于内联值。"""
    seen = {
        (key_channel(item), item["value"])
        for item in keys if item.get("status", "active") != "active"
    }
    for name, fields in channels.items():
        pair = name, fields.key
        if fields.key and pair not in seen:
            seen.add(pair)
            yield pair
    for item in keys:
        pair = key_channel(item), item["value"]
        if pair[0] in channels and pair[1] and pair not in seen:
            seen.add(pair)
            yield pair


def _make_endpoint(name: str, key: str, fields: ChannelFields) -> Dict[str, Any]:
    endpoint: Dict[str, Any] = {
        "type": f"custom_{name}", "url": fields.url, "key": key,
        "model": fields.model, "stream": fields.stream,
    }
    # 可选字段只在渠道显式配置时带上，未配置时保持旧的 dict 形态
    if fields.response_format:
        endpoint["response_format"] = fields.response_format
    if fields.protocol:
        endpoint["protocol"] = fields.protocol
    if fields.timeout is not None:
        endpoint["timeout"] = fields.timeout
    if fields.image_size and not fields.is_video:
        endpoint["image_size"] = fields.image_size
    return endpoint


def _order_endpoints(
    endpoints: List[Dict[str, Any]], channels: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """显式顺序优先；稳定排序保留同值、未设置渠道及其 Key 的原顺序。"""
    def order(endpoint):
        channel = channels.get(endpoint["type"][len("custom_"):])
        return channel_order_key(channel)

    return sorted(endpoints, key=order)


def build_drawing_endpoints() -> List[Dict[str, Any]]:
    """构建绘图端点列表（跳过标记为视频的渠道）。

    未设置请求顺序时，失败转移顺序与重构前保持一致：
    先是所有渠道里内联的 Key（按渠道顺序），再是 KeyManager 里的 Key（按 keys.json 顺序）。
    """
    channels = data_manager.get_channels()
    drawing = {}
    for name, info in channels.items():
        fields = _channel_fields(info)
        if not fields.is_video and fields.enabled and fields.url:
            drawing[name] = fields
    endpoints = [
        _make_endpoint(name, key, drawing[name])
        for name, key in available_keys(drawing, key_manager.get_all_keys())
    ]
    return _order_endpoints(endpoints, channels)


def build_video_endpoints(logger=None) -> List[Dict[str, Any]]:
    """视频保持原有渠道顺序，每个渠道内仍优先使用内联 Key。"""
    channels = data_manager.get_channels()
    video = {}
    for name, info in channels.items():
        fields = _channel_fields(info)
        if fields.is_video and fields.enabled and fields.url:
            video[name] = fields

    grouped: Dict[str, List[str]] = {name: [] for name in video}
    for name, key in available_keys(video, key_manager.get_all_keys()):
        grouped[name].append(key)

    endpoints = []
    for name, keys in grouped.items():
        if not keys and logger:
            logger.warning(f"[视频] 渠道 '{name}' 已启用但未找到有效Key (检查了 key_manager 和 data.json)")
        endpoints.extend(_make_endpoint(name, key, video[name]) for key in keys)
    return _order_endpoints(endpoints, channels)
