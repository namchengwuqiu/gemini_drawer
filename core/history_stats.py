"""按请求和按渠道尝试分别汇总已结束的绘图记录。"""

from collections import Counter, defaultdict
from math import ceil
from typing import Iterable

import json
import re


def _error_label(attempt: dict) -> str:
    """兼容历史错误文案。只返回固定分类和状态码，不把原始错误传给统计页。"""
    if attempt["status"] in ("interrupted", "cancelled"):
        return "已中断" if attempt["status"] == "interrupted" else "已取消"
    error = attempt.get("error", "")
    match = re.search(r"\bHTTP ([45][0-9]{2})\b", error)
    if match:
        return f"HTTP {match[1]}"
    if "超时" in error or "时间预算" in error or "Timeout" in error:
        return "超时"
    if "未包含可提取的图片" in error or "未取得可用图片" in error:
        return "未取得图片"
    if "策略" in error or "内容过滤" in error:
        return "模型拒绝"
    if "网络请求失败" in error:
        return "网络异常"
    if "不确定" in error:
        return "结果未确认"
    return "其他"


def _timing(seconds: list[float]) -> dict:
    if not seconds:
        return {"average_seconds": None, "p95_seconds": None}
    ordered = sorted(seconds)
    return {
        "average_seconds": round(sum(seconds) / len(seconds), 2),
        "p95_seconds": ordered[ceil(len(seconds) * 0.95) - 1],
    }


def summarize(rows: Iterable[tuple[str, float, str, str]]) -> dict:
    """一次绘图只计一次最终结果。同一渠道换 Key 时，每次尝试分别计数。"""
    durations = []
    generated = sent = first_success = 0
    times = defaultdict(list)
    successes = Counter()
    errors = defaultdict(Counter)
    all_errors = Counter()
    for status, elapsed, delivery, raw_attempts in rows:
        durations.append(elapsed)
        generated += status == "success"
        sent += delivery == "sent"
        attempts = json.loads(raw_attempts)
        if attempts and attempts[0]["status"] == "success":
            first_success += 1
        for attempt in attempts:
            if attempt["status"] == "running":
                continue
            name = attempt["channel"]
            times[name].append(attempt["elapsed_seconds"])
            if attempt["status"] == "success":
                successes[name] += 1
            else:
                label = _error_label(attempt)
                errors[name][label] += 1
                all_errors[label] += 1

    channels = [
        {"channel": name, "total": len(values), "success": successes[name],
         "errors": [list(item) for item in errors[name].most_common()], **_timing(values)}
        for name, values in times.items()
    ]
    channels.sort(key=lambda item: (-item["total"], item["channel"]))
    return {
        "summary": {"total": len(durations), "success": generated, "sent": sent,
                    "first_success": first_success, **_timing(durations)},
        "channels": channels,
        "errors": [list(item) for item in all_errors.most_common()],
    }
