"""从提示词正文识别文生图、单图和多图要求。"""

import re
from functools import lru_cache
from unicodedata import normalize


_ZH_DIGITS = "一二三四五六七八九"
_ZH_NUMBER = rf"(?:[1-9][0-9]?|[{_ZH_DIGITS}]?十[{_ZH_DIGITS}]?|[{_ZH_DIGITS}两俩])"
_EN_NUMBERS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
_EN_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
_EN_IMAGE = r"(?:images?|photos?|pictures?)"
_EN_REFERENCE = r"(?:reference|input|source|uploaded|provided)"

_INDEXED_IMAGES = re.compile(
    rf"(?<![构绘插竖横出])(?:图(?:片|像)?|照片)[ \t]*#?[ \t]*"
    rf"(?P<label>{_ZH_NUMBER}(?:[ \t]*[/~、][ \t]*{_ZH_NUMBER})*)"
    rf"(?![0-9{_ZH_DIGITS}十]|次元|维|视图|[ \t]*:[ \t]*[0-9])"
    rf"|第\s*(?:{_ZH_NUMBER}\s*(?:到|至|~|-)\s*第?\s*)?"
    rf"(?P<ordinal>{_ZH_NUMBER})\s*(?:张|幅)?\s*(?:参考|输入|上传|示例|原始)?(?:图(?:片|像)?|照片)"
    rf"|\b{_EN_IMAGE}[ \t_]*#?[ \t]*(?P<english>[1-9][0-9]?)\b"
    rf"(?![ \t]*:[ \t]*[0-9])"
    rf"|\b(?P<english_ordinal>{'|'.join(_EN_ORDINALS)})\s+(?:{_EN_REFERENCE}\s+)?{_EN_IMAGE}\b",
    re.IGNORECASE,
)

_COUNTED_IMAGES = re.compile(
    rf"(?P<qualified>{_ZH_NUMBER}|多|数)\s*[张幅]\s*(?:参考|输入|上传|提供的)\s*(?:图(?:片|像)?|照片)"
    rf"|(?:上传|提供|输入|参考|融合|合并|结合|基于)\s*(?:了|的|这)?\s*"
    rf"(?P<supplied>{_ZH_NUMBER}|多|数)\s*[张幅]\s*(?:图(?:片|像)?|照片)"
    rf"|(?P<as_reference>{_ZH_NUMBER}|多|数)\s*[张幅]\s*(?:图(?:片|像)?|照片)\s*(?:作为|用作|作|来做)(?:角色|外观|外貌)?参考"
    rf"|\b(?P<english>[1-9][0-9]?|{'|'.join(_EN_NUMBERS)}|multiple|several)\s+"
    rf"{_EN_REFERENCE}\s+(?:images|photos|pictures)\b",
    re.IGNORECASE,
)
_NUMBER_TOKEN = re.compile(_ZH_NUMBER)
_NUMBER_VALUES = {
    **{number: i for i, number in enumerate(_ZH_DIGITS, 1)},
    **{number: i for i, number in enumerate(_EN_NUMBERS, 1)},
    **{number: i for i, number in enumerate(_EN_ORDINALS, 1)},
    **dict.fromkeys(("两", "俩", "多", "数", "multiple", "several"), 2),
}


def _number_value(number: str) -> int:
    if number.isascii() and number.isdecimal():
        return int(number)
    if "十" in number:
        tens, ones = number.split("十")
        return 10 * _NUMBER_VALUES.get(tens, 1) + _NUMBER_VALUES.get(ones, 0)
    return _NUMBER_VALUES[number]


# 参考图 / 身份保持等信号。避免把普通的“参考某风格”当成输入图片。
_SOURCE = re.compile(
    r"参考(?:图|照|人物|角色|人脸|素材|原型)|參考(?:圖|照)|上传|上傳|原图|原照|原片|原始(?:图|照)"
    r"|参考\s*(?:第?一张|这张|所给|所附)?\s*(?:图|照片)|(?:图|照片)\s*[ab](?![a-z])"
    r"|(?:这|该|此)张?(?:角色|人物|肖像|人像|插画|插图)|(?:图像|图片|照片)(?:角色|人物|主体)"
    r"|(?:修改|编辑|重绘|重画|处理|转换)(?:这张|当前)?(?:图像|图片|照片)|제공한 이미지|添付画像|画像の人物"
    r"|如图所示|原人物|原角色|同一张脸|附上的|面部参考|人脸参考|照片中|照片里|这张图|以图为|看图"
    r"|reference[_ -]?(?:image|photo|face|[0-9])|(?:face|image|photo|upload)_reference|\breferences?\s*[\"']?\s*:"
    r"|(?:输入|源|所附|附件|示例|底|附|样|来|给定)(?:图|照)|提供的.{0,8}(?:图|照|人物|角色)"
    r"|(?:这|该|此|上|下)张?(?:图片|照片|图像)|这[幅个名位](?:图|角色|人物|人|女孩|男生|女生)"
    r"|(?:图|图片|照片|图像|相片)(?:中|里|上|中的)|(?:把|将|根据|基于|按照|针对)(?:此|该|这)?(?:图|照片)"
    r"|(?:保持|保留|还原|锁定|匹配|沿用|提取|替换|换掉|不改变|不要改变).{0,12}(?:面部|人脸|五官|脸部|长相|身份|原有|原本|原貌|特征)"
    r"|(?:人物|角色|脸部|五官|人脸|身份)(?:完全|严格)?(?:不变|一致性|锁定)|图生图|换脸|本人照片|我的照片"
    r"|\b(?:uploaded|attached|provided|supplied|reference|input|source|original|given|this|my|your)"
    r"[ _-]+(?:[a-z]+[ _-]+){0,3}(?:images?|photos?|photographs?|pictures?|selfies?|portraits?|references?)\b"
    r"|\b(?:of|from|in|using|based on) the (?:image|photo|picture|illustration|(?:game )?screenshot)\b"
    r"|\b(?:image|photo|face|identity)[ _-]+(?:reference|lock|input)|\b(?:from|in|as|use|using) (?:the )?reference\b"
    r"|\b(?:preserve|maintain|keep|match|same) .{0,36}?(?:face|identity|likeness|facial features)"
    r"|\b(?:convert|transform|turn|restyle|edit) (?:this|the|my|an? )"
)


@lru_cache(maxsize=4096)
def minimum_reference_images(prompt: str) -> int:
    """按正文估算输入张数，无明显参考图要求时返回 0。"""
    text = normalize("NFKC", prompt).lower()
    minimum = 0
    for match in _INDEXED_IMAGES.finditer(text):
        if labels := match["label"]:
            for number in _NUMBER_TOKEN.findall(labels):
                minimum = max(minimum, _number_value(number))
        else:
            minimum = max(minimum, _number_value(match[match.lastgroup]))
    for match in _COUNTED_IMAGES.finditer(text):
        minimum = max(minimum, _number_value(match[match.lastgroup]))
    return minimum or int(bool(_SOURCE.search(text)))


def reference_key(kind: str, name: str, entry: dict | str) -> str:
    """本地使用名称，画廊使用编号。大香蕉不同栏目可能共用 ID，旧格式没有 ID 时使用完整键。"""
    if kind == "banana" and isinstance(entry, dict) and entry.get("prompt_id"):
        section = str(entry.get("section_id") or "")
        return f"id:{len(section)}:{section}:{entry['prompt_id']}"
    return name


def manual_type(data: dict, kind: str, name: str, entry: dict | str) -> str:
    overrides = data.get(f"{kind}_reference_types", {})
    return overrides.get(reference_key(kind, name, entry), "auto")


def effective_refs(automatic: int, override: str) -> int:
    if override == "text":
        return 0
    if override == "single":
        return 1
    if override == "multi":
        return max(2, automatic)
    return automatic


def reference_type(refs: int) -> str:
    return "text" if refs == 0 else "single" if refs == 1 else "multi"


def preset_command(name: str, refs: int) -> str:
    """根据实际参考图要求生成可直接发送的指令。"""
    prefix = "/文生图+" if refs == 0 else "/+" if refs == 1 else "/多图+"
    return prefix + name
