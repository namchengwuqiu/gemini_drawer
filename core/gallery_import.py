"""解析 Prompt Gallery 静态站分片。在线更新和离线导入使用同一组校验与分类规则。"""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .gallery import Gallery, SCHEMA
from .prompt_references import minimum_reference_images


_ARGUMENT = re.compile(r'\{argument\s+name=\\?"[^"]*?\\?"\s+default=\\?"(.*?)\\?"\s*\}', re.S)
_TEMPLATE = re.compile(
    r'\{argument |\{填写\}|[【\[<{](?:(?:请?输入|插入|填写|你的)[^】\]}>]*|主体|主题|国家|品牌名称?|城市|角色名|'
    r'SUBJECT|BRAND NAME|CITY|COUNTRY|YOUR [A-Z ]+)[】\]}>]', re.I
)
_RESTRICTED = re.compile(
    r'性感写真|性感|挑逗|胸部丰满|巨乳|大胸|乳房|乳沟|臀沟|胸沟|露胸|内裤|蕾丝胸|泳衣|无衣物|无服装|裸露|裸体|全裸|赤裸|露点|情趣|乳头|性爱|色情|内衣|泳装|比基尼|透视装|'
    r'\b(?:nsfw|naked|nude|nudity|topless|lingerie|bikini|erotic|explicit|porn)\b', re.I
)


def manifest(js):
    # 仅解码 JS 内嵌 JSON，不执行下载的 JavaScript。

    def decode(marker):
        return json.JSONDecoder().raw_decode(js.split(marker, 1)[1])[0]

    shards = decode("window.PG_PROMPT_SHARDS=")
    if not shards or len(shards) > 512 or len({s["slug"] for s in shards}) != len(shards):
        raise ValueError("画廊分片目录无效")
    if any(not re.fullmatch("[a-z0-9-]+", s["slug"]) for s in shards):
        raise ValueError("非法分片名")
    return decode("})("), decode("window.PG_OPENNANA="), shards, decode("window.PG_PROMPTS_VER=")


def read_site(site):
    curated, expansion, shards, _ = manifest((site / "works.js").read_text(encoding="utf-8"))
    extra = json.loads((site / "works-opennana.json").read_text(encoding="utf-8"))
    metadata = {}
    for src, prefix, offset in [(curated, "", 1), (extra, "on-", 2)]:
        for row in src["r"]:
            title, cat, sub = row[offset:offset+3]
            metadata[prefix + str(row[0])] = (title, src["c"][cat], src["s"][sub])
    if len(metadata) != expansion["total"]:
        raise ValueError("画廊索引不完整")
    prompts = {}
    for shard in shards:
        slug = shard["slug"]
        chunk = json.loads((site / "prompts" / f"{slug}.json").read_text(encoding="utf-8"))
        if len(chunk) != shard["count"] or prompts.keys() & chunk.keys() or chunk.keys() - metadata.keys():
            raise ValueError(f"分片与索引不匹配 {slug}")
        prompts.update(chunk)
    # 站点用 JavaScript String.length 记录正文长度，按 UTF-16 码元校验跨版本混用。
    expected = {str(x[0]): x[8] for x in curated["r"] if x[8]}
    expected.update({"on-" + str(x[0]): x[11] for x in extra["r"] if x[11]})
    if not expected or prompts.keys() != expected.keys() or any(
        not isinstance(text, str) or not text.strip() or len(text.encode("utf-16-le")) != 2 * expected[key]
        for key, text in prompts.items()
    ):
        raise ValueError("提示词与画廊索引不一致")
    for key, (title, cat, sub) in metadata.items():
        yield key, title, cat, sub, prompts.get(key, "")


def build(records, data_dir, *, version=""):
    rows = {}
    counts = Counter()
    for key, title, cat, sub, raw in records:
        counts["total"] += 1
        content = _ARGUMENT.sub(lambda m: m[1], raw.strip())
        if not content:
            counts["empty"] += 1
            continue
        restricted = bool(_RESTRICTED.search(f"{cat} {title} {content}"))
        if content in rows:
            counts["duplicate"] += 1
            rows[content][5] |= restricted
            if cat == "修图编辑":
                rows[content][4] = max(rows[content][4], 1)
            continue
        refs = minimum_reference_images(content)
        if cat == "修图编辑":
            refs = max(refs, 1)
        rows[content] = [f"画廊{key}", title, f"{cat} / {sub}", content,
                         refs, restricted, not _TEMPLATE.search(content)]
    if not rows:
        raise ValueError("拒绝写入空词库")
    if not version:  # 在线更新只允许写入仍存在的暂存目录
        data_dir.mkdir(parents=True, exist_ok=True)
    target = Gallery(data_dir).path
    with TemporaryDirectory(dir=data_dir) as tmp:
        path = Path(tmp) / target.name
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)
            with db:
                db.execute("CREATE TABLE gallery_meta(version TEXT)")
                db.execute("INSERT INTO gallery_meta VALUES (?)", (version,))
                db.executemany("INSERT INTO prompts VALUES (?,?,?,?,?,?,?)", rows.values())
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("画廊数据库校验失败")
        path.replace(target)
    return dict(counts, imported=len(rows))
