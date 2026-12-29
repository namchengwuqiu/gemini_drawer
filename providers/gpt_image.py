"""OpenAI gpt-image 系列。

同一个协议名支持两种渠道形态，按**你配置的 URL** 自动选择：

- ``/chat/completions`` 形态：只暴露 chat 端点的中转站与本地 web2api 桥
  （例如 ``http://host:4399/v1/chat/completions`` + ``gpt-image-2``）。
  请求按 OpenAI chat 协议原样发到该地址，参考图以 Data URI 放进 messages，
  响应沿用既有的图片提取逻辑。
- ``/images/*`` 形态：OpenAI 官方及提供图片端点的中转。文生图发
  ``/v1/images/generations``；图生图走 multipart/form-data 上传原图到
  ``/v1/images/edits``。

两种形态的 URL 都会先归一成 base 再拼接，所以既能直接填图片端点，也能只填
API base，不会出现 ``/v1/images/generations/v1/images/generations`` 这类重复。
"""
from __future__ import annotations

import io
import math
import re

from PIL import Image, UnidentifiedImageError

from .base import DrawRequest, Endpoint, HttpCall, Provider
from .openai_compat import build_chat_completions_call

DEFAULT_MODEL = "gpt-image-2"

# Images API 需要像素宽高。4K 采用 UHD，避免超过 GPT Image 的 3840 像素长边上限。
_IMAGE_DIMENSIONS = {"1K": "1024x1024", "2K": "2048x2048", "4K": "3840x2160"}
_IMAGE_LONG_EDGES = {"1K": 1024, "2K": 2048, "4K": 3840}
_MIN_PIXELS = 655360
_MAX_PIXELS = 3840 * 2160
_RATIO_PATTERN = re.compile(r"(?<![\d.])([1-9]\d?)\s*[:：]\s*([1-9]\d?)(?![\d:：])")
_RATIO_LABEL = re.compile(r"(?:比例|宽高比|长宽比|画幅|aspect[ _-]*ratio|--ar)\s*[:：=]?\s*$", re.I)
_COMMON_RATIOS = {(1, 1), (2, 3), (3, 2), (3, 4), (4, 3), (4, 5), (5, 4),
                  (9, 16), (16, 9), (9, 21), (21, 9)}


def _requested_ratio(request: DrawRequest) -> float | None:
    if request.aspect_ratio:
        width, height = map(int, request.aspect_ratio.split(":"))
        return width / height
    # 明确写在提示词里的画幅优先于参考图；最后一次指定优先。
    ratios = []
    for match in _RATIO_PATTERN.finditer(request.prompt):
        width, height = map(int, match.groups())
        if not width or not height or not 1 / 3 <= width / height <= 3:
            continue
        if (width, height) in _COMMON_RATIOS or _RATIO_LABEL.search(request.prompt[:match.start()]):
            ratios.append(width / height)
    if ratios:
        return ratios[-1]
    if request.first_image:
        try:
            # 只读头部，不缩放、不重新编码参考图；考虑手机照片的 EXIF 旋转。
            with Image.open(io.BytesIO(request.first_image)) as image:
                width, height = image.size
                if image.getexif().get(274) in (5, 6, 7, 8):
                    width, height = height, width
                ratio = width / height
                if 1 / 3 <= ratio <= 3:
                    return ratio
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            pass
    return None


def _image_dimensions(endpoint: Endpoint, request: DrawRequest) -> str:
    ratio = _requested_ratio(request)
    if ratio is None:
        return _IMAGE_DIMENSIONS[endpoint.image_size] if endpoint.image_size else "auto"
    if re.search(r"gpt-image-1(?:[.-]|$)", endpoint.model_name, re.I):
        # 老模型只支持这三个标准画幅。
        return "1536x1024" if ratio > 1 else "1024x1536" if ratio < 1 else "1024x1024"

    # K 档位只决定长边，不再把竖图/横图一律覆盖成正方形。
    long_edge = _IMAGE_LONG_EDGES[endpoint.image_size or "1K"]
    width, height = (long_edge, long_edge / ratio) if ratio >= 1 else (long_edge * ratio, long_edge)
    area = width * height
    scale = math.sqrt(min(_MAX_PIXELS, max(_MIN_PIXELS, area)) / area)
    width, height = (max(16, round(side * scale / 16) * 16) for side in (width, height))
    if width > 3 * height:
        height = math.ceil(width / 3 / 16) * 16
    elif height > 3 * width:
        width = math.ceil(height / 3 / 16) * 16
    while width * height < _MIN_PIXELS:
        if width >= height and width + 16 <= 3 * height:
            width += 16
        elif height >= width and height + 16 <= 3 * width:
            height += 16
        elif width >= height:
            height += 16
        else:
            width += 16
    while width * height > _MAX_PIXELS:
        if width >= height:
            width -= 16
        else:
            height -= 16
    return f"{width}x{height}"

#: URL 里带这个片段就用 chat 形态
_CHAT_COMPLETIONS_MARKER = "/chat/completions"

#: 归一 base 时需要剥掉的端点后缀（含 chat，兼容历史写法）
_ENDPOINT_SUFFIXES = (
    "/v1/chat/completions",
    "/chat/completions",
    "/v1/images/generations",
    "/images/generations",
    "/v1/images/edits",
    "/images/edits",
)

_EXT_BY_MIME = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


def _images_base(url: str) -> str:
    """把配置的 URL 归一成可拼接 ``/v1/images/...`` 的 base。

    ``https://a.b/v1/images/generations`` → ``https://a.b``
    ``https://a.b/v1``                   → ``https://a.b``
    ``https://a.b``                      → ``https://a.b``
    """
    base = (url or "").rstrip("/")
    for suffix in _ENDPOINT_SUFFIXES:
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    base = base.rstrip("/")
    if base.endswith("/v1"):
        # 已经带版本段，拼接时不要再重复一次
        base = base[: -len("/v1")]
    return base


class GptImageProvider(Provider):
    protocol = "gpt_image"
    name = "gpt_image"
    #: images API 不支持本插件的 SSE 解析路径；chat 形态另按渠道 stream 开关处理
    supports_stream = False
    timeout = 180.0

    @classmethod
    def matches(cls, endpoint: Endpoint) -> bool:
        return "gpt-image" in endpoint.model_name.lower()

    @staticmethod
    def uses_chat_completions(endpoint: Endpoint) -> bool:
        """渠道 URL 是 chat 端点时走 chat 形态。"""
        return _CHAT_COMPLETIONS_MARKER in (endpoint.url or "")

    def build(self, endpoint: Endpoint, request: DrawRequest) -> HttpCall:
        if self.uses_chat_completions(endpoint):
            return self._build_chat(endpoint, request)
        return self._build_images(endpoint, request)

    def _build_chat(self, endpoint: Endpoint, request: DrawRequest) -> HttpCall:
        """chat 形态：与 OpenAI 兼容协议同构，原样发到渠道配置的地址。"""
        stream = bool(endpoint.stream)
        return build_chat_completions_call(
            endpoint,
            request,
            default_model=DEFAULT_MODEL,
            stream=stream,
            timeout=self.stream_timeout if stream else self.timeout,
            use_proxy=endpoint.type != "lmarena",
        )

    def _build_images(self, endpoint: Endpoint, request: DrawRequest) -> HttpCall:
        base = _images_base(endpoint.url)
        fields = {
            "model": endpoint.model_name or DEFAULT_MODEL,
            "prompt": request.prompt,
            "size": _image_dimensions(endpoint, request),
        }

        if not request.has_image:
            return HttpCall(
                url=f"{base}/v1/images/generations",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {endpoint.key}",
                },
                json=fields,
                timeout=self.timeout,
            )

        # 图生图：multipart 上传，不设 Content-Type，交给 httpx 生成 boundary
        mime = request.first_mime or "image/png"
        ext = _EXT_BY_MIME.get(mime, "png")
        return HttpCall(
            url=f"{base}/v1/images/edits",
            headers={"Authorization": f"Bearer {endpoint.key}"},
            files={"image": (f"input.{ext}", io.BytesIO(request.first_image), mime)},
            data=fields,
            timeout=self.timeout,
        )
