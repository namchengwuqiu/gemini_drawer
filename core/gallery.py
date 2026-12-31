"""只读 Prompt Gallery。按索引抽取名称，命中后才读正文。"""

from datetime import datetime
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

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

    def candidates(self, refs, show_restricted):
        return [row[0] for row in self._query(
            "SELECT name FROM prompts WHERE refs=? AND ready=1 AND restricted<=?",
            (refs, int(show_restricted)),
        )]

    def search(self, keyword, prompt_type="all"):
        # 与随机抽取共用导入时写入的 refs，先筛选再分页。
        conditions = {"all": "1", "text": "refs=0", "single": "refs=1", "multi": "refs>=2"}
        if prompt_type not in conditions:
            raise ValueError("画廊类型只支持全部、文生图、单图或多图。")
        sql = "SELECT name FROM prompts WHERE " + conditions[prompt_type]
        params = ()
        if keyword:
            sql += (" AND instr(lower(name || ' ' || source_title || ' ' || "
                    "section_title || ' ' || content), lower(?)) > 0")
            params = (keyword,)
        return [row[0] for row in self._query(sql + " ORDER BY rowid", params)]
