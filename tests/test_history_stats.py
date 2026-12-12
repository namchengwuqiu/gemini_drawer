"""统计范围、按请求和按渠道尝试计数、隐私与页面契约。"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import json
import pytest

from gemini_drawer.core import history
from gemini_drawer.core.history import history_store
from gemini_drawer.plugin import GeminiDrawerPlugin

NOW = datetime(2026, 12, 12, 8, tzinfo=timezone.utc)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(history, "_now", lambda: NOW.isoformat(timespec="milliseconds"))
    return history_store()


def record(i, *, age=1, status="success", source="gemini_text_draw", delivery="sent", attempts=None):
    return {
        "id": str(i), "revision": 1, "status": status, "source": source,
        "started_at": (NOW - timedelta(hours=age)).isoformat(timespec="milliseconds"),
        "delivery_status": delivery, "elapsed_seconds": i, "attempts": attempts or [],
        "prompt": "private text", "group_id": "private group", "previews": ["private preview"],
    }


def attempt(name, seconds, error="", status=None):
    return {"channel": name, "elapsed_seconds": seconds, "error": error,
            "status": status or ("failed" if error else "success")}


@pytest.mark.parametrize(("period", "expected"), [("24h", 1), ("7d", 3), ("30d", 4)])
def test_rolling_windows_include_boundary_but_not_future_running_or_tests(store, period, expected):
    for i, hours in enumerate((24, 25, 168, 720, 721, -1)):
        store.save(record(i, age=hours))
    store.save(record(8, source="channel_test"))
    store.save(record(9, status="running"))
    before = store.path.read_bytes()
    result = store.statistics(period)
    assert result["summary"]["total"] == expected
    assert result["channels"] == [] and result["counts"]["history"] == 8
    assert store.path.read_bytes() == before


async def test_statistics_api_counts_attempts_and_delivery_separately(store):
    store.save(record(30, attempts=[
        attempt("A", 4, "API请求失败 (HTTP 400)：private reason"),
        attempt("A", 8, "等待响应超时"), attempt("B", 12),
    ]))
    store.save(record(20, delivery="unknown", attempts=[attempt("A", 18)]))
    store.save(record(10, status="failed", delivery="not_tracked", attempts=[
        attempt("B", 8, "private upstream error"),
    ]))
    store.save(record(4, status="cancelled", delivery="not_tracked", attempts=[
        attempt("B", 2, "等待已取消", "cancelled"),
    ]))
    store.save(record(1, status="failed", delivery="not_tracked"))
    result = await GeminiDrawerPlugin().drawer_statistics()
    assert result["ok"] and result["summary"] == {
        "total": 5, "success": 2, "first_success": 1, "sent": 1,
        "average_seconds": 13, "p95_seconds": 30,
    }
    assert "private" not in json.dumps(result)
    first, second = result["channels"]
    assert first["channel"] == "A" and first["total"] == 3 and first["success"] == 1
    assert first["average_seconds"] == 10 and first["p95_seconds"] == 18
    assert dict(first["errors"]) == {"HTTP 400": 1, "超时": 1}
    assert dict(second["errors"]) == {"其他": 1, "已取消": 1}
    assert dict(result["errors"]) == {"HTTP 400": 1, "超时": 1, "其他": 1, "已取消": 1}


def test_nearest_rank_percentile_and_retention(store, monkeypatch):
    monkeypatch.setattr(history, "MAX_RECORDS", 20)
    for i in range(1, 22):
        store.save(record(i, age=22-i, attempts=[attempt("a", i)]))
    result = store.statistics("24h")
    assert result["limit"] == result["summary"]["total"] == 20
    assert result["channels"][0]["p95_seconds"] == result["summary"]["p95_seconds"] == 20


async def test_statistics_empty_invalid_and_corrupt_database(store):
    plugin = GeminiDrawerPlugin()
    for invalid in ["24", "1d", None, [], 7]:
        assert not (await plugin.drawer_statistics(invalid))["ok"]
    result = await plugin.drawer_statistics("30d")
    assert result["ok"] and result["summary"]["average_seconds"] is None
    assert not store.path.exists()
    store.path.write_bytes(b"bad")
    assert not (await plugin.drawer_statistics())["ok"]
    assert store.path.read_bytes() == b"bad"


def test_statistics_is_only_a_query():
    page = json.loads((Path(__file__).parents[1] / "webui.json").read_text())["pages"][0]
    query = page["queries"]["statistics"]
    assert query["api"] == "drawer_statistics"
    assert query["parameters"]["period"]["choices"] == ["24h", "7d", "30d"]
    assert "statistics" not in page["actions"]
