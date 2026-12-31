"""只读 Prompt Gallery。按索引抽取名称，命中后才读正文。"""

from datetime import datetime
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

from .prompt_references import effective_refs, reference_type

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE prompts (
    name TEXT PRIMARY KEY, source_title TEXT, section_title TEXT, content TEXT,
    refs INTEGER, restricted INTEGER, ready INTEGER
);
CREATE INDEX pool ON prompts(refs, ready, restricted, name);
"""


class Gallery:
    def __init__(self, data_dir: Path):
        self.path = data_dir.resolve() / "prompt_gallery.sqlite3"

    def _query(self, sql, params=()):
        if not self.path.is_file():
            return []
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                return db.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            logger.warning("读取提示词画廊失败，其他词库仍可用 %s", exc)
            return []

    def version(self):
        if not self._query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gallery_meta'"):
            return ""
        rows = self._query("SELECT version FROM gallery_meta")
        return rows[0][0] if rows else ""

    def synced_at(self):
        try:
            return datetime.fromtimestamp(self.path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        except FileNotFoundError:
            return ""

    def count(self):
        rows = self._query("SELECT count(*) FROM prompts")
        return rows[0][0] if rows else 0

    def get(self, name):
        rows = self._query("SELECT * FROM prompts WHERE name=?", (name,))
        return dict(rows[0]) if rows else None

    def get_page(self, names):
        if not names:
            return {}
        placeholders = ",".join("?" for _ in names)
        return {row["name"]: dict(row) for row in self._query(
            f"SELECT * FROM prompts WHERE name IN ({placeholders})", names,
        )}

    def candidates(self, refs, show_restricted, overrides=None):
        overrides = overrides or {}
        names = [row[0] for row in self._query(
            "SELECT name FROM prompts WHERE refs=? AND ready=1 AND restricted<=?",
            (refs, int(show_restricted)),
        ) if row[0] not in overrides]
        # 手动改入此类的词条仍须检查是否存在、是否为待填模板、是否限制级。
        changed = [name for name, mode in overrides.items() if mode == reference_type(refs)]
        for start in range(0, len(changed), 500):
            for name, row in self.get_page(changed[start:start + 500]).items():
                if row["ready"] and (show_restricted or not row["restricted"]):
                    names.append(name)
        return names

    def search(self, keyword, prompt_type="all", overrides=None):
        if prompt_type not in ("all", "text", "single", "multi"):
            raise ValueError("画廊类型只支持全部、文生图、单图或多图。")
        sql = "SELECT name, refs FROM prompts"
        params = ()
        if keyword:
            sql += (" WHERE instr(lower(name || ' ' || source_title || ' ' || "
                    "section_title || ' ' || content), lower(?)) > 0")
            params = (keyword,)
        overrides = overrides or {}
        return [name for name, refs in self._query(sql + " ORDER BY rowid", params)
                if prompt_type == "all" or reference_type(effective_refs(refs, overrides.get(name, "auto"))) == prompt_type]
