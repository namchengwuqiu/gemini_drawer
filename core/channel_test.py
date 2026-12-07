"""管理页单渠道真实生成测试；短 RPC 启动、后台执行、只读查询结果。"""
from __future__ import annotations

import asyncio
import base64
import re
import time
from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO

from PIL import Image, ImageDraw

from .budget import TimeBudget
from .history import DrawingTrace, drawing_trace, _thumbnail
from .pipeline import endpoint_wait_seconds, run_drawing
from .video import process_video_generation, describe_video_protocol, VIDEO_CHANNEL_SAFETY_SECONDS
from ..providers import DrawRequest, Endpoint, resolve_provider
from ..utils import download_image
from ..utils.limits import MAX_IMAGE_BYTES, MAX_VIDEO_BYTES
from ..utils.log import logger, redact_request, sanitize_upstream_text

MAX_JOBS = 50
MAX_RUNNING = 4
DEFAULT_IMAGE_PROMPT = "画一只坐在窗边的小橘猫，柔和日光，简洁背景，只生成一张图片。"
DEFAULT_VIDEO_PROMPT = "一只小橘猫坐在窗边，缓缓转头看向镜头，柔和日光，镜头稳定。"


def reference_image() -> bytes:
    """小型固定测试图，不读取用户自拍底图或聊天附件。"""
    image = Image.new("RGB", (512, 512), "#e7edf2")
    draw = ImageDraw.Draw(image)
    draw.ellipse((150, 90, 362, 302), fill="#e7a34c")
    draw.rectangle((120, 320, 392, 420), fill="#4c7898")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _decode(raw: str, limit: int) -> bytes:
    if len(raw) > (limit + 2) // 3 * 4 + 128:
        raise ValueError("生成结果超过大小上限。")
    try:
        data = base64.b64decode(raw.split("base64,", 1)[-1], validate=True)
    except ValueError as exc:
        raise ValueError("上游返回的媒体数据不是有效 Base64。") from exc
    if not data or len(data) > limit:
        raise ValueError("生成结果为空或超过大小上限。")
    return data


def _verify_image(data: bytes) -> tuple[int, int]:
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 40_000_000:
                raise ValueError("图片像素数超过测试预览上限。")
            image.load()
            return image.size
    except Exception as exc:
        raise ValueError("上游返回了数据，但无法解码为有效图片。") from exc


def _video_size(raw: str) -> int:
    data = _decode(raw, MAX_VIDEO_BYTES)
    if not (len(data) >= 16 and (b"ftyp" in data[:32] or data.startswith(b"\x1aE\xdf\xa3")
                               or (data.startswith(b"RIFF") and data[8:12] == b"AVI "))):
        raise ValueError("上游返回了数据，但不是可识别的视频文件。")
    return len(data)


class ChannelTests:
    def __init__(self, webui):
        self.webui = webui
        self.jobs: dict[str, dict] = {}
        self.latest: dict[str, str] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.lock = asyncio.Lock()
        self.closed = False

    def status(self, record_id: str, job_id: str = "", *, previews: bool = True) -> dict:
        job = self.jobs.get(job_id or self.latest.get(record_id, ""))
        if job_id and (job is None or job["record_id"] != record_id):
            raise ValueError("测试记录已过期或插件已重载，请刷新后查看。")
        if job is None:
            return {"record_id": record_id, "job_id": "", "status": "idle"}
        state = {key: value for key, value in job.items() if key != "started_clock" and (previews or key != "previews")}
        if state["status"] == "running":
            state["elapsed_seconds"] = round(time.monotonic() - job["started_clock"], 2)
        return deepcopy(state)

    async def start(self, record_id: str, version: str, request_id: str, prompt: str,
                    use_reference: bool, proxy: str | None) -> dict:
        if not isinstance(request_id, str) or re.fullmatch(r"[a-f0-9]{32}", request_id) is None:
            raise ValueError("测试请求标识无效，请重新打开测试窗口。")
        if not isinstance(prompt, str) or len(prompt) > 2000 or type(use_reference) is not bool:
            raise ValueError("测试提示词最多 2000 字符，参考图开关必须是布尔值。")
        async with self.lock:
            if self.closed:
                raise ValueError("插件正在重载，暂时不能开始测试。")
            # 同一操作重传和同渠道重复点击都只等待原任务，包括瞬间完成的任务。
            if request_id in self.jobs:
                return self.status(record_id, request_id)
            current = self.status(record_id)
            if current["status"] == "running":
                return current
            if len(self.tasks) >= MAX_RUNNING:
                raise ValueError("已有 4 个渠道正在测试，请等待其中一个完成。")
            endpoint, is_video = await asyncio.to_thread(self.webui.channel_test_endpoint, record_id, version)
            if self.closed:
                raise ValueError("插件正在重载，暂时不能开始测试。")
            if is_video:
                if describe_video_protocol(endpoint)[0] is None:
                    raise ValueError("无法识别视频协议，请先编辑渠道并选择协议。")
            elif resolve_provider(Endpoint.from_dict(endpoint)) is None:
                raise ValueError("无法识别图片协议，请先编辑渠道并选择协议。")
            prompt = prompt.strip() or (DEFAULT_VIDEO_PROMPT if is_video else DEFAULT_IMAGE_PROMPT)
            while len(self.jobs) >= MAX_JOBS:
                old = next(key for key in self.jobs if key not in self.tasks)
                previous = self.jobs.pop(old)
                if self.latest.get(previous["record_id"]) == old:
                    del self.latest[previous["record_id"]]
            async with redact_request(endpoint["key"]):
                job = {"job_id": request_id, "record_id": record_id, "version": version, "status": "running",
                       "message": "正在提交生成请求…", "is_video": is_video,
                       "model": sanitize_upstream_text(endpoint.get("model") or "渠道默认模型", 200),
                       "prompt": sanitize_upstream_text(prompt, 2000), "use_reference": use_reference,
                       "started_at": datetime.now(timezone.utc).isoformat(), "started_clock": time.monotonic(),
                       "elapsed_seconds": 0, "previews": [], "image_count": 0}
            self.jobs[request_id] = job
            self.latest[record_id] = request_id
            task = asyncio.create_task(self._run(job, endpoint, prompt, use_reference, proxy))
            self.tasks[request_id] = task
            task.add_done_callback(lambda _: self.tasks.pop(request_id, None))
            return self.status(record_id, request_id)

    async def _run(self, job: dict, endpoint: dict, prompt: str, use_reference: bool, proxy: str | None):
        # 仅将选中渠道的一个端点传入现有管线，失败不会调用其他 Key 或渠道。
        trace = None if job["is_video"] else DrawingTrace(source="channel_test")
        async with redact_request(endpoint["key"]):
            try:
                reference = await asyncio.to_thread(reference_image) if use_reference else None
                if job["is_video"]:
                    budget = TimeBudget(VIDEO_CHANNEL_SAFETY_SECONDS + 90, reserve_seconds=0)
                    result, error = await budget.run(lambda: process_video_generation(
                        prompt, base64.b64encode(reference).decode() if reference else None,
                        "image/png" if reference else None, [endpoint], proxy, logger, budget=budget))
                    if not result:
                        raise ValueError(error or "没有返回视频。")
                    size = await asyncio.to_thread(_video_size, result)
                    job.update(status="success", media_bytes=size, message=f"生成成功，已取得视频文件（{size / 1024 / 1024:.2f} MB）。")
                else:
                    with drawing_trace(trace):
                        budget = TimeBudget(endpoint_wait_seconds(Endpoint.from_dict(endpoint)) + 120, reserve_seconds=0)
                        async def generate_and_verify():
                            images, error = await run_drawing(
                                DrawRequest(prompt, [reference] if reference else [], ["image/png"] if reference else []),
                                [endpoint], proxy, logger, budget=budget)
                            if not images:
                                raise ValueError(error or "没有返回图片。")
                            job["message"] = "已取得生成结果，正在验证图片…"
                            raw = images[0]
                            if raw.startswith(("https://", "http://")):
                                data = await download_image(raw, proxy, timeout=budget.stage_timeout(60))
                                if not data:
                                    raise ValueError("已取得图片地址，但下载失败，请检查下载策略或上游图床。")
                                raw = base64.b64encode(data).decode()
                            else:
                                data = await asyncio.to_thread(_decode, raw, MAX_IMAGE_BYTES)
                            width, height = await asyncio.to_thread(_verify_image, data)
                            preview = await asyncio.to_thread(_thumbnail, raw)
                            await trace.generated([raw], "", delivery_expected=False)
                            trace.record["image_count"] = len(images)
                            job.update(status="success", image_count=len(images), width=width, height=height,
                                       previews=[preview] if preview else [],
                                       message=f"生成成功，返回 {len(images)} 张图片，已验证首张（{width} × {height}）。")
                        await budget.run(generate_and_verify)
            except asyncio.CancelledError:
                job.update(status="interrupted", message="测试因插件重载中断，上游任务可能仍在执行。")
                raise
            except (TimeoutError, asyncio.TimeoutError):
                job.update(status="failed", message="测试等待超时，上游任务可能仍在执行，请稍后核对。")
            except Exception as exc:
                job.update(status="failed", message=sanitize_upstream_text(exc, 1000) or "测试失败，请检查插件日志。")
            finally:
                job["elapsed_seconds"] = round(time.monotonic() - job["started_clock"], 2)
                if trace is not None:
                    # 管线中生成成功后仍须完成下载验证；测试从不向聊天发送内容。
                    if trace.record is not None:
                        trace.record["delivery_status"] = "not_tracked"
                        job["history_id"] = trace.record["id"]
                        if job["status"] != "success":
                            trace.record["image_count"] = 0
                    await trace.finish(cancelled=job["status"] == "interrupted", error=job["message"])

    async def close(self):
        self.closed = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for job in self.jobs.values():
            if job["status"] == "running":
                job.update(status="interrupted", message="测试因插件重载中断，上游任务可能仍在执行。")
