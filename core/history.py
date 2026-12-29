"""绘图记录：按请求隔离，持久化摘要和缩略图，记录失败不影响生成或投递。"""
from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from PIL import Image

from .history_stats import summarize
from .managers import data_manager
from ..utils.log import logger, sanitize_upstream_text, set_request_secrets, reset_request_secrets

MAX_RECORDS = 1000
MAX_PREVIEWS = 4
STATUSES = {"running", "success", "failed", "cancelled", "interrupted"}
_active: ContextVar[DrawingTrace | None] = ContextVar("drawing_history", default=None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _live_record(payload: str) -> dict:
    record = json.loads(payload)
    if record["status"] == "running":
        record["elapsed_seconds"] = round(max(0, time.time() - datetime.fromisoformat(record["started_at"]).timestamp()), 2)
        for attempt in record["attempts"]:
            if attempt["status"] == "running" and attempt.get("started_at"):
                attempt["elapsed_seconds"] = round(max(0, time.time() - datetime.fromisoformat(attempt["started_at"]).timestamp()), 2)
    return record


class DrawingHistoryStore:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _connect(self):
        connection = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=2)
            with connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS drawings (
                    id TEXT PRIMARY KEY, started_at TEXT NOT NULL, status TEXT NOT NULL,
                    revision INTEGER NOT NULL, search_text TEXT NOT NULL, payload TEXT NOT NULL
                )""")
                connection.execute("CREATE INDEX IF NOT EXISTS drawings_time ON drawings(started_at DESC, id DESC)")
                yield connection
        except sqlite3.Error as exc:
            raise ValueError("绘图记录无法读写，请检查 drawing_history.sqlite3 的权限、磁盘空间或文件完整性。") from exc
        finally:
            if connection is not None:
                connection.close()

    def save(self, record: dict) -> None:
        searchable = {key: value for key, value in record.items() if key != "previews"}
        with self._connect() as conn:
            conn.execute("""INSERT INTO drawings VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET status=excluded.status, revision=excluded.revision,
                    search_text=excluded.search_text, payload=excluded.payload
                WHERE excluded.revision >= drawings.revision""", (
                record["id"], record["started_at"], record["status"], record["revision"],
                json.dumps(searchable, ensure_ascii=False).casefold(), json.dumps(record, ensure_ascii=False),
            ))
            # 进行中的记录始终保留，已结束的记录最多保留最近 1000 条。
            conn.execute("""DELETE FROM drawings WHERE id IN (
                SELECT id FROM drawings WHERE status != 'running'
                ORDER BY started_at DESC, id DESC LIMIT -1 OFFSET ?
            )""", (MAX_RECORDS,))

    def recent_status_prompts(self, user_id: str, group_id: str) -> tuple[str, ...]:
        """群内共享取景记忆，私聊按用户区分。多图响应只要首张确认送达就计入。"""
        if not self.path.exists() or not (user_id or group_id):
            return ()
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT json_extract(payload, '$.prompt') FROM drawings
                WHERE status = 'success'
                  AND json_extract(payload, '$.source') = 'gemini_autonomous_draw'
                  AND json_extract(payload, '$.sent_count') > 0
                  AND json_extract(payload, '$.group_id') = ?
                  AND (? != '' OR json_extract(payload, '$.user_id') = ?)
                ORDER BY started_at DESC, id DESC LIMIT 8
            """, (group_id, group_id, user_id))
            return tuple(prompt for (prompt,) in rows if isinstance(prompt, str))

    def statistics(self, period: str) -> dict:
        """按开始时间滚动统计。SQL 只投影计时和尝试数据，不加载提示词或缩略图。"""
        days = {"24h": 1, "7d": 7, "30d": 30}
        if not isinstance(period, str) or period not in days:
            raise ValueError("统计范围只支持最近 24 小时、7 天或 30 天。")
        end = _now()
        start = (datetime.fromisoformat(end) - timedelta(days=days[period])).isoformat(timespec="milliseconds")
        window = {"start": start, "end": end, "limit": MAX_RECORDS}
        if not self.path.exists():
            return {**window, "counts": {"history": 0}, **summarize(())}
        with self._connect() as conn:
            total = conn.execute("SELECT count(*) FROM drawings").fetchone()[0]
            rows = conn.execute("""
                SELECT status, json_extract(payload, '$.elapsed_seconds'),
                       json_extract(payload, '$.delivery_status'), json_extract(payload, '$.attempts')
                FROM drawings
                WHERE started_at BETWEEN ? AND ? AND status != 'running'
                  AND json_extract(payload, '$.source') != 'channel_test'
            """, (start, end))
            return {**window, "counts": {"history": total}, **summarize(rows)}

    def list_records(self, search: str = "", page: int = 1, status: str = "all") -> dict:
        if type(page) is not int or page < 1:
            raise ValueError("页码必须是正整数。")
        if status not in STATUSES | {"all"}:
            raise ValueError("不支持的绘图状态。")
        if not isinstance(search, str) or len(search) > 200:
            raise ValueError("搜索内容不能超过 200 字符。")
        if not self.path.exists():
            return {"rows": [], "total": 0, "page": 1, "pages": 1, "counts": {"history": 0}}
        with self._connect() as conn:
            where = "WHERE instr(search_text, ?) > 0 AND (? = 'all' OR status = ?)"
            args = (search.casefold(), status, status)
            total = conn.execute("SELECT count(*) FROM drawings " + where, args).fetchone()[0]
            count = conn.execute("SELECT count(*) FROM drawings").fetchone()[0]
            pages = max(1, (total + 19) // 20)
            page = min(page, pages)
            records = conn.execute("SELECT payload FROM drawings " + where +
                " ORDER BY started_at DESC, id DESC LIMIT 20 OFFSET ?", (*args, (page - 1) * 20)).fetchall()
        rows = []
        for (payload,) in records:
            record = _live_record(payload)
            row = {key: value for key, value in record.items()
                   if key not in {"prompt", "attempts", "previews", "revision"}}
            row["preview"] = record["prompt"][:160]
            row["attempt_count"] = len(record["attempts"])
            row["preview_count"] = len(record["previews"])
            rows.append(row)
        return {"rows": rows, "total": total, "page": page, "pages": pages, "counts": {"history": count}}

    def count(self) -> int:
        if not self.path.exists():
            return 0
        with self._connect() as conn:
            return conn.execute("SELECT count(*) FROM drawings").fetchone()[0]

    def detail(self, record_id: str) -> dict:
        if self.path.exists():
            with self._connect() as conn:
                row = conn.execute("SELECT payload FROM drawings WHERE id = ?", (record_id,)).fetchone()
            if row:
                return {"id": record_id, "readonly": True, "payload": _live_record(row[0])}
        raise ValueError("绘图记录不存在或已超过保留上限，请刷新列表。")

    def recover_interrupted(self) -> None:
        if not self.path.exists():
            return
        with self._connect() as conn:
            rows = conn.execute("SELECT payload FROM drawings WHERE status = 'running'").fetchall()
            for (payload,) in rows:
                record = json.loads(payload)
                record.update(status="interrupted", finished_at=_now(), revision=record["revision"] + 1,
                              error="插件重启或重载，未能确认本次绘图的最终结果。")
                if record["delivery_status"] == "pending":
                    record["delivery_status"] = "unknown"
                for attempt in record["attempts"]:
                    if attempt["status"] == "running":
                        attempt.update(status="interrupted", error=record["error"])
                searchable = {key: value for key, value in record.items() if key != "previews"}
                conn.execute("UPDATE drawings SET status=?, revision=?, search_text=?, payload=? WHERE id=?", (
                    "interrupted", record["revision"], json.dumps(searchable, ensure_ascii=False).casefold(),
                    json.dumps(record, ensure_ascii=False), record["id"],
                ))


def history_store() -> DrawingHistoryStore:
    if data_manager.data_dir is None:
        raise ValueError("插件数据目录尚未初始化。")
    return DrawingHistoryStore(data_manager.data_dir / "drawing_history.sqlite3")


def _thumbnail(raw: str) -> str | None:
    # 不额外请求结果 URL。URL 图片在既有下载/发送流程拿到字节后再生成缩略图。
    if raw.startswith(("https://", "http://")) or len(raw) > 32 * 1024 * 1024:
        return None
    try:
        content = base64.b64decode(raw.split("base64,", 1)[-1])
        with Image.open(BytesIO(content)) as image:
            if image.width * image.height > 40_000_000:
                return None
            image.thumbnail((320, 320))
            output = BytesIO()
            image.convert("RGB").save(output, format="JPEG", quality=65)
        if output.tell() > 32_000:
            return None
        return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    except Exception:
        return None


class DrawingTrace:
    def __init__(self, *, source: str = "绘图管线", user_id: str = "", group_id: str = ""):
        self.source = source
        self.user_id = user_id
        self.group_id = group_id
        self.record: dict | None = None
        self.store: DrawingHistoryStore | None = None
        self.started = time.monotonic()
        self.attempt_started = self.started

    async def persist(self) -> None:
        if self.record is None:
            return
        self.record["revision"] += 1
        self.record["elapsed_seconds"] = round(time.monotonic() - self.started, 2)
        try:
            self.store = self.store or history_store()
            await asyncio.to_thread(self.store.save, deepcopy(self.record))
        except Exception as exc:
            logger.warning("绘图记录保存失败（不影响生成或发送）: %s", type(exc).__name__)

    async def start(self, request) -> None:
        if self.record is not None:
            self.record.update(prompt=sanitize_upstream_text(request.prompt, max_length=16000),
                               reference_count=len(request.images))
            await self.persist()
            return
        self.started = time.monotonic()
        self.record = {
            "id": uuid4().hex, "started_at": _now(), "finished_at": "", "revision": 0,
            "source": self.source, "user_id": str(self.user_id or ""), "group_id": str(self.group_id or ""),
            "prompt": sanitize_upstream_text(request.prompt, max_length=16000),
            "reference_count": len(request.images), "status": "running", "error": "",
            "channel": "", "model": "", "image_count": 0, "sent_count": 0,
            "delivery_status": "not_tracked", "delivery_error": "", "elapsed_seconds": 0,
            "attempts": [], "previews": [],
        }
        await self.persist()

    async def begin_attempt(self, endpoint, protocol: str) -> None:
        self.attempt_started = time.monotonic()
        model = endpoint.model_name
        path = unquote(urlsplit(endpoint.url).path)
        if not model and "/models/" in path:
            model = path.rsplit("/models/", 1)[-1].split(":", 1)[0]
        attempt = {"channel": sanitize_upstream_text(endpoint.type.removeprefix("custom_"), 200),
                   "model": sanitize_upstream_text(model, 200), "protocol": protocol,
                   "image_size": endpoint.image_size or "渠道默认", "status": "running", "error": "",
                   "elapsed_seconds": 0, "started_at": _now()}
        self.record.update(channel=attempt["channel"], model=attempt["model"])
        self.record["attempts"].append(attempt)
        await self.persist()

    async def end_attempt(self, status: str, error: str = "") -> None:
        self.record["attempts"][-1].update(
            status=status, error=sanitize_upstream_text(error, 1000),
            elapsed_seconds=round(time.monotonic() - self.attempt_started, 2),
        )
        await self.persist()

    async def add_preview(self, raw: str) -> None:
        if self.record is None or len(self.record["previews"]) >= MAX_PREVIEWS:
            return
        preview = await asyncio.to_thread(_thumbnail, raw)
        if preview and preview not in self.record["previews"]:
            self.record["previews"].append(preview)

    async def generated(self, images: list[str], error: str, *, delivery_expected: bool) -> None:
        self.record.update(image_count=len(images), error=sanitize_upstream_text(error, 1000))
        self.record["delivery_status"] = "pending" if images and delivery_expected else "not_tracked"
        for raw in images[:MAX_PREVIEWS]:
            await self.add_preview(raw)
        await self.persist()

    async def finish(self, *, cancelled: bool = False, error: str = "") -> None:
        if self.record is None:
            return
        record = self.record
        record["finished_at"] = _now()
        record["status"] = "success" if record["image_count"] else "cancelled" if cancelled else "failed"
        if not record["image_count"]:
            record["error"] = record["error"] or sanitize_upstream_text(error, 1000) or "生成未完成。"
        if record["delivery_status"] != "not_tracked":
            record["delivery_status"] = ("sent" if record["sent_count"] >= record["image_count"] else
                                         "partial" if record["sent_count"] else "unknown")
            if record["delivery_status"] == "partial":
                record["delivery_error"] = f"仅确认发送 {record['sent_count']}/{record['image_count']} 张图片，其余未确认发送。"
            elif record["delivery_status"] != "sent":
                record["delivery_error"] = sanitize_upstream_text(error, 1000) or "图片未全部确认发送。"
        await self.persist()


def current_trace() -> DrawingTrace | None:
    return _active.get()


@contextmanager
def drawing_trace(trace: DrawingTrace):
    """为管理页等非聊天入口绑定记录，生命周期由调用方负责。"""
    token = _active.set(trace)
    try:
        yield trace
    finally:
        _active.reset(token)


async def start_drawing(prompt: str) -> None:
    trace = current_trace()
    if trace is not None:
        await trace.start(SimpleNamespace(prompt=prompt, images=[]))


async def note_image_delivery(raw: str, sent: bool) -> None:
    trace = current_trace()
    if trace is not None and trace.record is not None:
        if sent:
            trace.record["sent_count"] += 1
        await trace.add_preview(raw)
        await trace.persist()


def track_drawing_entry(func):
    """入口上下文覆盖取图、生成和发送；拒绝访问和空提示词不产生记录。"""
    @wraps(func)
    async def wrapped(self, *args, **kwargs):
        if current_trace() is not None:
            return await func(self, *args, **kwargs)
        from .guards import message_user_id
        message = getattr(self, "message", None) or getattr(self, "action_message", None)
        source = getattr(self, "command_name", "") or getattr(self, "action_name", "") or type(self).__name__
        if getattr(self, "action_data", {}).get("single_image_only"):
            source = "gemini_autonomous_draw"
        trace = DrawingTrace(source=str(source), user_id=getattr(self, "user_id", "") or message_user_id(message),
                             group_id=getattr(self, "group_id", "") or
                             (self._get_current_group_id() if hasattr(self, "_get_current_group_id") else ""))
        token = _active.set(trace)
        error, cancelled = "", False
        try:
            result = await func(self, *args, **kwargs)
            if isinstance(result, tuple) and len(result) > 1:
                error = str(result[1] or "")
            return result
        except asyncio.CancelledError:
            cancelled, error = True, "本次等待已取消，上游生成或发送状态可能不确定。"
            raise
        except Exception as exc:
            error = sanitize_upstream_text(exc, 1000)
            raise
        finally:
            try:
                await trace.finish(cancelled=cancelled, error=error)
            finally:
                _active.reset(token)
    return wrapped


def track_generation(func):
    @wraps(func)
    async def wrapped(request, endpoints, proxy, logger, *args, **kwargs):
        # 不消费迭代器两次；已知凭据在记录提示词/错误之前统一脱敏。
        from ..providers import Endpoint
        endpoints = [ep if isinstance(ep, Endpoint) else Endpoint.from_dict(ep) for ep in endpoints]
        secret_token = set_request_secrets(*(ep.key for ep in endpoints))
        owner = current_trace() is None
        trace = current_trace() or DrawingTrace()
        token = _active.set(trace)
        error, cancelled = "", False
        try:
            await trace.start(request)
            images, error = await func(request, endpoints, proxy, logger, *args, **kwargs)
            await trace.generated(images, error, delivery_expected=not owner)
            return images, error
        except asyncio.CancelledError:
            cancelled, error = True, "本次等待已取消，上游生成状态可能不确定。"
            raise
        except Exception as exc:
            error = sanitize_upstream_text(exc, 1000)
            raise
        finally:
            try:
                if owner:
                    await trace.finish(cancelled=cancelled, error=error)
            finally:
                _active.reset(token)
                reset_request_secrets(secret_token)
    return wrapped
