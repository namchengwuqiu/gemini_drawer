"""验证识图工具正确取图并把不确定结果传给 Planner。"""

import base64
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_drawer.core.persona_match import _verdict
from gemini_drawer.plugin import GeminiDrawerPlugin


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted, index", [(False, 1), (True, 1), (False, 0)])
async def test_identify_self_loads_requested_image(monkeypatch, tmp_path, quoted, index):
    image_data = b"test image bytes " * 32
    image = {"type": "image", "binary_data_base64": base64.b64encode(image_data).decode()}
    picture = {"message_id": "pic", "session_id": "stream", "raw_message": [{"type": "image"}, image]}
    question = {"message_id": "ask", "session_id": "stream", "reply_to": "pic", "raw_message": []}
    get_message = AsyncMock(side_effect=[question, picture] if quoted else [picture])
    identify = AsyncMock(return_value="uncertain")
    (tmp_path / "base.jpg").write_bytes(b"reference")
    monkeypatch.setattr(GeminiDrawerPlugin, "_reference_path", lambda self: tmp_path / "base.jpg")
    monkeypatch.setattr("gemini_drawer.core.persona_match._request_verdict", identify)

    plugin = GeminiDrawerPlugin()
    plugin.set_plugin_config({
        "plugin": {"config_version": "1.16.0"},
        "selfie": {"enable": True, "decision_model": "  我的识图模型  "},
    })
    plugin._ctx = SimpleNamespace(message=SimpleNamespace(get_by_id=get_message), logger=logging.getLogger(__name__))

    result = await plugin.handle_identify_self("ask" if quoted else "pic", image_index=index, stream_id="stream")

    assert [call.args[0] for call in get_message.await_args_list] == (["ask", "pic"] if quoted else ["pic"])
    assert all(call.kwargs["stream_id"] == "stream" for call in get_message.await_args_list)
    if index == 0:
        assert not result["success"]
        identify.assert_not_awaited()
        return
    assert result["success"] and result["verdict"] == "uncertain"
    assert "不确定" in result["content"]
    assert identify.await_args.args[1:] == (image_data, "我的识图模型", None)


@pytest.mark.parametrize(
    "confidence, probability, expected",
    [(0.94, 0.97, "match"), (0.45, 0.97, "uncertain"), (0.94, 0.55, "uncertain")],
)
def test_low_confidence_or_probability_prevents_a_match(confidence, probability, expected):
    answer = {"choice": "match", "confidence": confidence, "probabilities": {"match": probability}}
    assert _verdict(answer) == expected
