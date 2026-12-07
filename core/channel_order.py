"""渠道列表与请求流程共用的排序规则，以及管理页的插入式顺序调整。"""
from typing import Any

MAX_REQUEST_ORDER = 2147483647


def request_order(channel: Any) -> int | None:
    value = channel.get("request_order") if isinstance(channel, dict) else None
    return value if type(value) is int and 1 <= value <= MAX_REQUEST_ORDER else None


def channel_order_key(channel: Any) -> tuple[int, int]:
    order = request_order(channel)
    return (0, order) if order is not None else (1, 0)


def _is_video(channel: Any) -> bool:
    return isinstance(channel, dict) and bool(channel.get("is_video", False))


def reposition_channel(channels: dict, name: str, replacement: dict | None) -> int:
    """计算其他渠道的新顺序，全部校验后一起更新当前快照。

    移动已有渠道时先腾出原位置，再插入新位置；新建渠道直接插入。
    图片和视频各自调整，默认顺序保持不变，禁用渠道仍保留排位。
    原数据允许同序号，仍被其他渠道占用的旧位置不能提前收拢。
    """
    old = channels.get(name)
    previous, target = request_order(old), request_order(replacement)
    previous_video, target_video = _is_video(old), _is_video(replacement)
    if (previous, previous_video) == (target, target_video):
        return 0

    close_gap = previous is not None and not any(
        peer != name and request_order(info) == previous and _is_video(info) == previous_video
        for peer, info in channels.items()
    )
    updates = {}
    for peer, info in channels.items():
        order = request_order(info)
        if peer == name or order is None:
            continue
        next_order = order
        if close_gap and _is_video(info) == previous_video and order > previous:
            next_order -= 1
        if target is not None and _is_video(info) == target_video and next_order >= target:
            next_order += 1
        if next_order > MAX_REQUEST_ORDER:
            raise ValueError("自动后移会超过请求顺序上限，请先调小同类渠道中的最大顺序；未保存任何修改。")
        if next_order != order:
            updates[peer] = {**info, "request_order": next_order}
    channels.update(updates)
    return len(updates)
