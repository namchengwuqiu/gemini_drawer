"""Google Gemini 原生 generateContent 协议。"""
from __future__ import annotations

from typing import Any, Dict, List

from .base import DrawRequest, Endpoint, HttpCall, Provider
from ..core.channel_url import with_api_key, is_gemini_suffix


class GeminiProvider(Provider):
    protocol = "gemini"
    name = "gemini"
    supports_stream = True

    @classmethod
    def matches(cls, endpoint: Endpoint) -> bool:
        return is_gemini_suffix(endpoint.url)

    def build(self, endpoint: Endpoint, request: DrawRequest) -> HttpCall:
        parts: List[Dict[str, Any]] = []

        # 多图时给每张图加序号标签，帮助模型区分参考图
        multi = len(request.images) > 1
        for i in range(len(request.images)):
            if multi:
                parts.append({"text": f"Image {i + 1}:"})
            parts.append(
                {
                    "inline_data": {
                        "mime_type": request.mime_types[i],
                        "data": request.b64(i),
                    }
                }
            )

        parts.append({"text": f"Prompt: {request.prompt}" if multi else request.prompt})

        payload = {
            "contents": [{"parts": parts}],
            "safetySettings": [
                {
                    "category": "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                    "threshold": "BLOCK_NONE",
                }
            ],
        }

        if endpoint.image_size or request.aspect_ratio:
            image_config = {}
            if endpoint.image_size:
                image_config["imageSize"] = endpoint.image_size
            if request.aspect_ratio:
                image_config["aspectRatio"] = request.aspect_ratio
            payload["generationConfig"] = {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": image_config,
            }

        stream = self.wants_stream(endpoint)
        return HttpCall(
            url=with_api_key(endpoint.url, endpoint.key),
            headers={"Content-Type": "application/json"},
            json=payload,
            stream=stream,
            timeout=self.stream_timeout if stream else self.timeout,
        )
