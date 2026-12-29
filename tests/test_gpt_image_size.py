"""防止分辨率档位覆盖画幅，导致中转将输出图片拉伸。"""
import io

from PIL import Image
import pytest

from gemini_drawer.providers import DrawRequest, Endpoint, GptImageProvider


def reference(width=900, height=1600, orientation=None):
    output = io.BytesIO()
    image = Image.new("RGB", (width, height), "white")
    exif = image.getexif()
    if orientation is not None:
        exif[274] = orientation
    image.save(output, format="JPEG", exif=exif)
    return output.getvalue()


def build(prompt="画一只猫", *, size="2K", image=None, model="gpt-image-2.6-sunburst"):
    endpoint = Endpoint(type="custom_test", url="https://example.com/v1/images/generations",
                        model=model, image_size=size)
    request = DrawRequest(prompt=prompt, images=[image] if image else [],
                          mime_types=["image/jpeg"] if image else [])
    return GptImageProvider().build(endpoint, request)


@pytest.mark.parametrize("prompt", [
    "图片比例9:16，画一只猫", "最终图片比例：9：16", "aspect ratio 9:16",
    "a portrait poster, 9:16", "画一只猫 --ar 9:16",
])
def test_prompt_portrait_ratio_is_not_forced_square(prompt):
    assert build(prompt).json["size"] == "1152x2048"


def test_last_ratio_wins_and_overrides_reference():
    call = build("原来是9:16，改为图片比例16:9", image=reference())
    assert call.data["size"] == "2048x1152"


@pytest.mark.parametrize(("width", "height", "expected"), [
    (900, 1600, "1152x2048"), (1600, 900, "2048x1152"), (800, 800, "2048x2048"),
])
def test_edits_keep_reference_ratio_and_original_bytes(width, height, expected):
    raw = reference(width, height)
    call = build(image=raw)
    assert call.data["size"] == expected
    assert call.files["image"][1].read() == raw


def test_exif_orientation_is_respected_without_reencoding():
    raw = reference(1600, 900, orientation=6)
    call = build(image=raw)
    assert call.data["size"] == "1152x2048"
    assert call.files["image"][1].read() == raw


def test_default_size_still_sends_known_ratio_to_square_defaulting_relays():
    call = build("图片比例9:16", size=None)
    width, height = map(int, call.json["size"].split("x"))
    assert width < height
    assert width / height == pytest.approx(9 / 16, rel=0.02)


@pytest.mark.parametrize("prompt", ["画一只猫", "09:16 的街道", "12:30 的咖啡馆"])
def test_unspecified_ratio_keeps_existing_default(prompt):
    assert build(prompt).json["size"] == "2048x2048"
    assert build(prompt, size=None).json["size"] == "auto"


def test_unreadable_reference_does_not_break_request_building():
    assert build(image=b"not-a-real-image").data["size"] == "2048x2048"


@pytest.mark.parametrize("size", ["1K", "2K", "4K"])
@pytest.mark.parametrize("ratio", ["1:1", "9:16", "16:9", "3:1", "1:3", "4:5"])
def test_dimensions_meet_pixel_edge_and_alignment_limits(size, ratio):
    width, height = map(int, build(f"图片比例{ratio}", size=size).json["size"].split("x"))
    a, b = map(int, ratio.split(":"))
    assert width % 16 == height % 16 == 0
    assert max(width, height) <= 3840
    assert 1 / 3 <= width / height <= 3
    assert 655360 <= width * height <= 3840 * 2160
    assert width / height == pytest.approx(a / b, rel=0.03)


def test_4k_portrait_does_not_become_landscape():
    assert build("图片比例9:16", size="4K").json["size"] == "2160x3840"


def test_legacy_model_uses_supported_portrait_size():
    assert build("图片比例9:16", model="gpt-image-1.5").json["size"] == "1024x1536"


def test_chat_protocol_is_unchanged():
    endpoint = Endpoint(type="custom_test", url="https://example.com/v1/chat/completions",
                        model="gpt-image-2.6-sunburst", image_size="2K")
    call = GptImageProvider().build(endpoint, DrawRequest(prompt="图片比例9:16"))
    assert call.json["image_config"] == {"image_size": "2K"}
    assert "size" not in call.json


@pytest.mark.parametrize(("ratio", "expected"), [
    ("4:3", "2048x1536"), ("3:4", "1536x2048"), ("16:9", "2048x1152"), ("9:16", "1152x2048"),
])
def test_status_ratio_overrides_square_reference_and_prompt(ratio, expected):
    request = DrawRequest("底图比例1:1", [reference(640, 640)], ["image/jpeg"], aspect_ratio=ratio)
    endpoint = Endpoint(type="test", url="https://example.com/v1/images/edits",
                        model="gpt-image-2.6-sunburst", image_size="2K")
    assert GptImageProvider().build(endpoint, request).data["size"] == expected


@pytest.mark.parametrize("size", [None, "2K"])
def test_status_ratio_passed_to_other_backends(size):
    from gemini_drawer.providers import AgnesImageProvider, GeminiProvider, OpenAICompatProvider

    request = DrawRequest("环境半身", aspect_ratio="4:3")
    endpoint = Endpoint(type="test", url="https://example.com", model="gemini-flash-image", image_size=size)
    config = GeminiProvider().build(endpoint, request).json["generationConfig"]["imageConfig"]
    assert config["aspectRatio"] == "4:3" and config.get("imageSize") == size
    chat = OpenAICompatProvider().build(endpoint, request).json
    config = chat["extra_body"]["google"]["image_config"]
    assert config["aspect_ratio"] == "4:3" and config.get("image_size") == size
    assert AgnesImageProvider().build(endpoint, request).json["ratio"] == "4:3"
