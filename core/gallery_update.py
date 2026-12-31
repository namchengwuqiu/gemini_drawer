"""在同一文件系统暂存下载和建库结果。只有仍在运行的更新任务可以发布新库。"""

import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .gallery import Gallery
from .gallery_import import build, manifest, read_site

_SITE = "https://lukaizj.github.io/prompt-gallery/site/"


async def _download(client, path, *, version=None):
    params = {"v": version} if version else {}
    for attempt in range(3):
        try:
            async with client.stream("GET", _SITE + path, params=params) as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 32 * 1024 * 1024:
                        raise ValueError("画廊文件过大")
                return data
        except httpx.HTTPError as exc:
            if attempt == 2 or (isinstance(exc, httpx.HTTPStatusError)
                                and exc.response.status_code < 500 and exc.response.status_code != 429):
                raise
            await asyncio.sleep(1 + attempt)


def _index(raw):
    _, extra, shards, version = manifest(raw.decode("utf-8"))
    if not version or not extra["v"] or not extra["total"]:
        raise ValueError("画廊缺少版本或数量信息")
    return extra["v"], [s["slug"] for s in shards], version, hashlib.sha256(raw).hexdigest()


async def update_gallery(gallery: Gallery, proxy, progress):
    progress("正在检查画廊版本…")
    async with httpx.AsyncClient(proxy=proxy, timeout=45.0) as client:
        raw = await _download(client, "works.js")
        extra_version, slugs, version, digest = await asyncio.to_thread(_index, raw)
        if await asyncio.to_thread(gallery.version) == digest and (count := await asyncio.to_thread(gallery.count)):
            return f"提示词画廊已是最新版本，共 {count} 条。"

        with TemporaryDirectory(dir=gallery.path.parent) as tmp:
            site = Path(tmp)
            (site / "prompts").mkdir()
            await asyncio.to_thread((site / "works.js").write_bytes, raw)
            limit = asyncio.Semaphore(5)
            done = 0
            total = len(slugs) + 1

            async def fetch(path, ver):
                nonlocal done
                async with limit:
                    data = await _download(client, path, version=ver)
                    await asyncio.to_thread((site / path).write_bytes, data)
                    done += 1
                    progress(f"正在下载画廊数据（{done}/{total}）…")

            progress(f"正在下载画廊数据（0/{total}）…")
            async with asyncio.TaskGroup() as group:
                group.create_task(fetch("works-opennana.json", extra_version))
                for slug in slugs:
                    group.create_task(fetch(f"prompts/{slug}.json", version))

            progress("正在校验分片、去重并识别参考图要求…")
            # 线程只能写临时目录，取消或热重载后不会覆盖现用库。
            stats = await asyncio.to_thread(build, read_site(site), site, version=digest)
            Gallery(site).path.replace(gallery.path)
            return f"提示词画廊更新完成，共 {stats['imported']} 条，已合并 {stats.get('duplicate', 0)} 条重复内容。"
