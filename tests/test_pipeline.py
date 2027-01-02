"""绘图管线的端到端测试：用 httpx.MockTransport 假造各家 API 的响应。

覆盖的是重构最容易出错的部分——多端点失败转移、Key 健康度记账、
SSE 累积解析、以及 lmarena 的特例（不记账、不走代理）。
"""
import asyncio
import base64
import json

import httpx
import pytest

from gemini_drawer.core import pipeline
from gemini_drawer.core.budget import TimeBudget
from gemini_drawer.providers import DrawRequest, HttpCall
from gemini_drawer.core.errors import SubmissionUncertainError

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 32
IMG_B64 = base64.b64encode(b"generated-image-bytes" * 80).decode()

GEMINI_URL = "https://gemini.example/v1beta/models/m:generateContent"
OPENAI_URL = "https://openai.example/v1/chat/completions"
DOUBAO_URL = "https://doubao.example/api/v3/images/generations"


class FakeKeyManager:
    """记录 record_key_usage 的调用，替代真实的 keys.json 读写。"""

    def __init__(self):
        self.calls = []

    def record_key_usage(self, key, success, force_disable=False, *, channel):
        self.calls.append({"key": key, "success": success, "force_disable": force_disable})


@pytest.fixture
def fake_keys(monkeypatch):
    fake = FakeKeyManager()
    monkeypatch.setattr(pipeline, "key_manager", fake)
    return fake


@pytest.fixture
def mock_http(monkeypatch):
    """把 pipeline 内部新建的 AsyncClient 换成挂了 MockTransport 的客户端。"""
    state = {"handler": None, "requests": [], "client_kwargs": []}

    real_client = httpx.AsyncClient

    def factory(**kwargs):
        state["client_kwargs"].append(dict(kwargs))  # 先留档，下面会改动 kwargs
        kwargs.pop("proxy", None)
        kwargs.pop("transport", None)
        return real_client(transport=httpx.MockTransport(_dispatch), **kwargs)

    def _dispatch(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        return state["handler"](request)

    monkeypatch.setattr(pipeline.httpx, "AsyncClient", factory)
    return state


def gemini_image_response():
    return {"candidates": [{"content": {"parts": [{"inlineData": {"data": IMG_B64}}]}}]}


def openai_image_response():
    return {"choices": [{"message": {"content": f"![img](data:image/png;base64,{IMG_B64})"}}]}


def endpoint(type_="custom_g", url=GEMINI_URL, key="k1", model=None, stream=False):
    return {"type": type_, "url": url, "key": key, "model": model, "stream": stream}


def second_endpoint(key="k2"):
    return endpoint(type_="custom_o", url=OPENAI_URL, key=key, model="m")


async def test_backoff_defers_only_repeated_server_errors_and_restores_on_success(mock_http, fake_keys, monkeypatch):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)
    endpoints = [endpoint(), second_endpoint()]
    request = DrawRequest(prompt="示例")
    hosts = []
    failures = {"gemini.example"}

    def handler(req):
        host = req.url.host
        hosts.append(host)
        if host in failures:
            return httpx.Response(500)
        data = gemini_image_response() if host == "gemini.example" else openai_image_response()
        return httpx.Response(200, json=data)

    mock_http["handler"] = handler

    async def draw(order, **kwargs):
        hosts.clear()
        assert await pipeline.run_drawing(request, endpoints, None, _logger(), **kwargs) == ([IMG_B64], "")
        assert hosts == order

    for _ in range(3):
        await draw(["gemini.example", "openai.example"])
    assert all(entry["success"] for entry in fake_keys.calls)
    await draw(["openai.example"])
    await draw(["gemini.example", "openai.example"], server_error_backoff_seconds=0)
    failures.clear()
    failures.add("openai.example")
    await draw(["openai.example", "gemini.example"])
    await draw(["gemini.example"])
    assert endpoints[0]["type"] == "custom_g"


def test_backoff_preserves_priority_groups_and_isolates_credentials_and_modes(monkeypatch):
    from types import SimpleNamespace
    from gemini_drawer.providers import Endpoint

    clock = SimpleNamespace(monotonic=lambda: 100.0)
    monkeypatch.setattr(pipeline, "time", clock)
    a, b, c, d = [Endpoint.from_dict(endpoint(key=key)) for key in ("a", "b", "c", "d")]
    original = [a, b, c, d]
    state = pipeline._backoff
    for _ in range(3):
        for ep in (a, c):
            state.record(ep, False, True)
    assert state.order(original, False, 30, _logger()) == [b, d, a, c]
    assert state.order(original, True, 30, _logger()) == original
    assert state.order([a], False, 30, _logger()) == [a]
    assert state.order([c, a], False, 30, _logger()) == [c, a]
    assert state.order([Endpoint.from_dict(endpoint(model="new", key="a")), b], False, 30, _logger())[0].model == "new"
    clock.monotonic = lambda: 130.0
    assert state.order(original, False, 30, _logger()) == original


@pytest.mark.parametrize("status", [400, 429])
async def test_client_errors_interrupt_the_server_error_streak(status, mock_http, fake_keys, monkeypatch):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)
    codes = iter([500, 502, status, 503])
    mock_http["handler"] = lambda r: httpx.Response(next(codes))
    for _ in range(4):
        await pipeline.run_drawing(DrawRequest(prompt="p"), [endpoint()], None, _logger())
    mock_http["handler"] = lambda r: httpx.Response(200, json=gemini_image_response())
    await pipeline.run_drawing(DrawRequest(prompt="p"), [endpoint(), second_endpoint()], None, _logger())
    assert [r.url.host for r in mock_http["requests"]] == ["gemini.example"] * 5


@pytest.mark.asyncio
async def test_first_endpoint_success_records_key(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(200, json=gemini_image_response())

    img, err = await pipeline.run_drawing(
        DrawRequest(prompt="一只猫"), [endpoint()], None, _logger()
    )

    assert img == [IMG_B64]
    assert err == ""
    assert fake_keys.calls == [{"key": "k1", "success": True, "force_disable": False}]


@pytest.mark.asyncio
async def test_falls_over_to_second_endpoint(mock_http, fake_keys):
    """明确被拒绝的失败（4xx）才换端点；5xx 按提交不确定处理（见 test_budget_pipeline）。"""
    def handler(request):
        if "bad.example" in str(request.url):
            return httpx.Response(403, text="upstream rejected")
        return httpx.Response(200, json=openai_image_response())

    mock_http["handler"] = handler
    endpoints = [
        endpoint(type_="custom_bad", url="https://bad.example/v1/chat/completions", key="k-bad", model="m"),
        endpoint(type_="custom_ok", url=OPENAI_URL, key="k-good", model="m"),
    ]

    img, err = await pipeline.run_drawing(DrawRequest(prompt="p"), endpoints, None, _logger())

    assert img == [IMG_B64]
    assert err == ""
    assert fake_keys.calls == [
        {"key": "k-bad", "success": False, "force_disable": False},
        {"key": "k-good", "success": True, "force_disable": False},
    ]


@pytest.mark.asyncio
async def test_gpt_image_chat_url_goes_to_chat_endpoint(mock_http, fake_keys):
    """本地 web2api 桥只暴露 /chat/completions：gpt-image 渠道必须按 chat 协议
    原样发到该地址，并从 chat 响应里提取图片，而不是改写到 /v1/images/generations。"""
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["content_type"] = request.headers.get("content-type", "")
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json=openai_image_response())

    mock_http["handler"] = handler
    chat_url = "http://host.docker.internal:4399/v1/chat/completions"

    img, err = await pipeline.run_drawing(
        DrawRequest(prompt="一只猫", images=[PNG], mime_types=["image/png"]),
        [endpoint(type_="custom_gpt_image", url=chat_url, key="k1", model="gpt-image-2")],
        None,
        _logger(),
    )

    assert img == [IMG_B64]
    assert err == ""
    assert seen["url"] == chat_url
    assert seen["body"]["model"] == "gpt-image-2"
    assert seen["body"]["messages"][0]["content"][0] == {"type": "text", "text": "一只猫"}
    assert seen["body"]["messages"][0]["content"][1]["type"] == "image_url"
    # 参考图以 Data URI 内联在 JSON 里，不能是 multipart 上传
    assert seen["content_type"].startswith("application/json")


@pytest.mark.asyncio
async def test_429_force_disables_key(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(429, text="quota exceeded")

    img, err = await pipeline.run_drawing(DrawRequest(prompt="p"), [endpoint()], None, _logger())

    assert img == []
    assert "429" in err
    assert fake_keys.calls == [{"key": "k1", "success": False, "force_disable": True}]


@pytest.mark.asyncio
async def test_all_endpoints_fail_returns_last_error(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(400, text="bad request")

    img, err = await pipeline.run_drawing(
        DrawRequest(prompt="p"), [endpoint(key="a"), endpoint(key="b")], None, _logger()
    )

    assert img == []
    assert "400" in err
    assert [c["key"] for c in fake_keys.calls] == ["a", "b"]


@pytest.mark.asyncio
async def test_unrecognized_endpoint_is_skipped_not_attempted(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(200, json=gemini_image_response())

    img, err = await pipeline.run_drawing(
        DrawRequest(prompt="p"),
        [endpoint(type_="custom_weird", url="https://a.b/unknown-shape")],
        None,
        _logger(),
    )

    assert img == []
    assert "没有可用的绘图端点" in err
    assert mock_http["requests"] == []   # 没发出任何请求
    assert fake_keys.calls == []          # 也没冤枉任何 Key


@pytest.mark.asyncio
async def test_api_200_without_image_surfaces_model_reason(mock_http, fake_keys):
    """模型拒绝作图时应把原因透传给用户，而不是一句笼统的失败。"""
    mock_http["handler"] = lambda r: httpx.Response(
        200,
        json={"promptFeedback": {"blockReason": "SAFETY"}},
    )

    img, err = await pipeline.run_drawing(DrawRequest(prompt="p"), [endpoint()], None, _logger())

    assert img == []
    assert "SAFETY" in err
    assert fake_keys.calls == [{"key": "k1", "success": False, "force_disable": False}]


@pytest.mark.asyncio
async def test_sse_stream_accumulates_before_extracting(mock_http, fake_keys):
    """半截 base64 分布在多个 chunk 里，必须等流结束再提取，否则图片会被截断。"""
    half = len(IMG_B64) // 2
    chunks = [
        "![img](data:image/png;base64,",
        IMG_B64[:half],
        IMG_B64[half:],
        ")",
    ]
    body = "".join(
        f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n\n" for c in chunks
    ) + "data: [DONE]\n\n"

    mock_http["handler"] = lambda r: httpx.Response(
        200, content=body.encode(), headers={"Content-Type": "text/event-stream"}
    )

    img, err = await pipeline.run_drawing(
        DrawRequest(prompt="p"),
        [endpoint(type_="custom_o", url=OPENAI_URL, key="k1", model="m", stream=True)],
        None,
        _logger(),
    )

    assert img == [IMG_B64]          # 完整，未被截断
    assert err == ""


@pytest.mark.parametrize("stream,body", [
    (True, "data: [DONE]\n\n"),
    (True, 'data: {"choices":[{"delta":{"content":"generation failed"}}]}\n\ndata: [DONE]\n\n'),
    (False, '{"choices": []}'),
    (False, '{"truncated":'),
])
async def test_response_without_image_tries_next_channel(mock_http, fake_keys, monkeypatch, stream, body):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)

    def handler(request):
        if request.url.host == "first.example":
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=openai_image_response())

    mock_http["handler"] = handler
    attempts = pipeline.DrawingAttempts()
    img, err = await pipeline.run_drawing(
        DrawRequest("p"),
        [endpoint("custom_web2api2k", "https://first.example/v1/chat/completions", "k1", "m", stream), second_endpoint()],
        None, _logger(), budget=TimeBudget(280, reserve_seconds=0), attempts=attempts,
    )
    assert img == [IMG_B64] and not err
    assert len(mock_http["requests"]) == attempts.count == 2
    assert fake_keys.calls == [{"key": "k2", "success": True, "force_disable": False}]


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, asyncio.TimeoutError])
async def test_stream_transport_failure_after_200_tries_next_channel(mock_http, fake_keys, monkeypatch, failure):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": generating\n\n"
            raise failure("upstream failed")

    def handler(request):
        if request.url.host == "first.example":
            return httpx.Response(200, stream=BrokenStream())
        return httpx.Response(200, json=openai_image_response())

    mock_http["handler"] = handler
    img, err = await pipeline.run_drawing(
        DrawRequest("p"),
        [endpoint("custom_web2api2k", "https://first.example/v1/chat/completions", "k1", "m", True), second_endpoint()],
        None, _logger(),
    )
    assert img == [IMG_B64] and not err
    assert len(mock_http["requests"]) == 2
    assert fake_keys.calls == [{"key": "k2", "success": True, "force_disable": False}]


async def test_empty_provider_result_respects_remaining_budget(mock_http, fake_keys, monkeypatch):
    now = [0.0]
    budget = TimeBudget(100, reserve_seconds=0, clock=lambda: now[0])

    class EmptyProvider:
        task_timeout = None

        def build(self, endpoint, request):
            return HttpCall(endpoint.url)

        async def fetch(self, *args):
            now[0] = 70.0
            return []

    monkeypatch.setattr(pipeline, "resolve_provider", lambda ep: EmptyProvider())
    attempts = pipeline.DrawingAttempts()
    img, err = await pipeline.run_drawing(
        DrawRequest("p"), [endpoint(), second_endpoint()], None, _logger(), budget=budget, attempts=attempts,
    )
    assert not img and "剩余时间不足" in err
    assert attempts.count == 1 and not fake_keys.calls


async def test_empty_results_exhaust_channels_once(mock_http, fake_keys, monkeypatch):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)
    mock_http["handler"] = lambda r: httpx.Response(200, json={"choices": []})
    attempts = pipeline.DrawingAttempts()
    img, err = await pipeline.run_drawing(
        DrawRequest("p"), [second_endpoint("k1"), second_endpoint("k2")], None, _logger(), attempts=attempts,
    )
    assert not img and "没有更多可用端点" in err and "未自动切换" not in err
    assert len(mock_http["requests"]) == attempts.count == 2
    assert not fake_keys.calls


async def test_accepted_async_task_still_prevents_channel_switch(mock_http, fake_keys, monkeypatch):
    class AcceptedTaskProvider:
        task_timeout = 120.0

        def build(self, endpoint, request):
            return HttpCall(endpoint.url)

        async def fetch(self, call, client, *args):
            await client.post(call.url)
            raise SubmissionUncertainError("任务结果不确定")

    mock_http["handler"] = lambda r: httpx.Response(200, json={"id": "task-1"})
    monkeypatch.setattr(pipeline, "resolve_provider", lambda ep: AcceptedTaskProvider())
    img, err = await pipeline.run_drawing(
        DrawRequest("p"), [endpoint(), second_endpoint()], None, _logger(),
    )
    assert not img and "未自动切换" in err
    assert len(mock_http["requests"]) == 1 and not fake_keys.calls


@pytest.mark.asyncio
async def test_lmarena_is_not_key_accounted_and_bypasses_proxy(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(200, json=openai_image_response())

    img, _ = await pipeline.run_drawing(
        DrawRequest(prompt="p"),
        [{"type": "lmarena", "url": "http://127.0.0.1:666/v1/chat/completions", "key": ""}],
        "http://127.0.0.1:7890",
        _logger(),
    )

    assert img == [IMG_B64]
    assert fake_keys.calls == []                              # 无 Key 中转不参与记账
    assert mock_http["client_kwargs"][0]["proxy"] is None     # 且不走代理


@pytest.mark.asyncio
async def test_normal_endpoint_uses_configured_proxy(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(200, json=gemini_image_response())

    await pipeline.run_drawing(
        DrawRequest(prompt="p"), [endpoint()], "http://127.0.0.1:7890", _logger()
    )

    assert mock_http["client_kwargs"][0]["proxy"] == "http://127.0.0.1:7890"


@pytest.mark.asyncio
async def test_image_request_reaches_provider_payload(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(200, json=gemini_image_response())

    await pipeline.run_drawing(
        DrawRequest(prompt="换个风格", images=[PNG], mime_types=["image/png"]),
        [endpoint()],
        None,
        _logger(),
    )

    sent = json.loads(mock_http["requests"][0].content)
    parts = sent["contents"][0]["parts"]
    assert parts[0]["inline_data"]["data"] == base64.b64encode(PNG).decode()
    assert parts[1]["text"] == "换个风格"


@pytest.mark.asyncio
async def test_doubao_url_response_is_returned_as_url(mock_http, fake_keys):
    mock_http["handler"] = lambda r: httpx.Response(
        200, json={"data": [{"url": "https://cdn.example/out.png"}]}
    )

    img, _ = await pipeline.run_drawing(
        DrawRequest(prompt="p"),
        [endpoint(type_="custom_d", url=DOUBAO_URL, key="ark", model="doubao-x")],
        None,
        _logger(),
    )

    assert img == ["https://cdn.example/out.png"]


@pytest.mark.asyncio
async def test_async_task_provider_uses_whole_task_timeout(mock_http, fake_keys, monkeypatch):
    """单次 HTTP timeout 不能当作整个任务的上限（F8）：fetch 比 call.timeout 慢仍应完成。"""
    class SlowTaskProvider:
        task_timeout = 5.0

        def build(self, endpoint, request):
            return HttpCall(url="https://task.example/api?endpoint=image", timeout=0.01)

        async def fetch(self, call, client, logger, debug_mode=False):
            await asyncio.sleep(0.05)
            return [IMG_B64]

    monkeypatch.setattr(pipeline, "resolve_provider", lambda ep: SlowTaskProvider())
    monkeypatch.setattr(pipeline, "describe_protocol", lambda ep: ("test_task", False))

    img, err = await pipeline.run_drawing(
        DrawRequest(prompt="p"), [endpoint()], None, _logger(),
        budget=TimeBudget(100.0, reserve_seconds=0.0),
    )

    assert img == [IMG_B64]
    assert err == ""


@pytest.mark.asyncio
async def test_one_shot_provider_timeout_retries_next_endpoint(mock_http, fake_keys, monkeypatch):
    """一次性 provider 的 fetch 超过 call.timeout：绝对期限不被抬高，未收到响应则换端点。"""
    calls = []

    class SlowOnceProvider:
        task_timeout = None

        def build(self, endpoint, request):
            return HttpCall(url="https://task.example/api", timeout=0.01)

        async def fetch(self, call, client, logger, debug_mode=False):
            # 单次请求 0.01 秒的绝对期限不能被抬高；超时后继续下一个端点。
            calls.append(call.url)
            await asyncio.sleep(0.05)
            return [IMG_B64]

    monkeypatch.setattr(pipeline, "resolve_provider", lambda ep: SlowOnceProvider())
    monkeypatch.setattr(pipeline, "describe_protocol", lambda ep: ("openai_chat", False))

    img, err = await pipeline.run_drawing(
        DrawRequest(prompt="p"), [endpoint(key="k1"), second_endpoint()], None, _logger(),
        budget=TimeBudget(100.0, reserve_seconds=0.0),
    )

    assert img == []
    assert calls == ["https://task.example/api", "https://task.example/api"]
    assert "没有更多可用端点" in err
    assert fake_keys.calls == []      # 结果不确定的超时不记 Key 失效
    assert mock_http["requests"] == []


def _logger():
    import logging

    return logging.getLogger("test.pipeline")


async def test_same_key_different_channel_failure_and_success(mock_http, monkeypatch):
    from gemini_drawer.core.managers import key_manager

    for name in ("a", "b"):
        key_manager.add_keys(["shared"], name)
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0)
    responses = [httpx.Response(401), httpx.Response(200, json=gemini_image_response())]
    mock_http["handler"] = lambda _: responses.pop(0)
    result, error = await pipeline.run_drawing(
        DrawRequest(prompt="test"), [endpoint(type_="custom_" + name, key="shared") for name in ("a", "b")],
        None, _logger(),
    )
    assert result and not error
    first, second = key_manager.get_all_keys()
    assert first["error_count"] == 1 and second["error_count"] == 0
    assert first["last_used"] and second["last_used"]


async def test_request_logs_only_include_metadata(mock_http, fake_keys, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    mock_http["handler"] = lambda _: httpx.Response(200, json=gemini_image_response())
    private_text = "private drawing request"
    image = b"private photo content" * 100
    result, _ = await pipeline.run_drawing(
        DrawRequest(prompt=private_text, images=[image], mime_types=["image/png"]),
        [endpoint(key="example-secret")], None, _logger(), debug_mode=True,
    )
    assert result and "参考图 1 张" in caplog.text
    assert "Payload" not in caplog.text and "example-secret" not in caplog.text
    assert private_text not in caplog.text and base64.b64encode(image).decode()[:24] not in caplog.text
