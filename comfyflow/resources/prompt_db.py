"""本地二次元提示词知识库：Anima 59k 画师、Danbooru 标签与双语词典 RAG。

整合自 comfy-prompt-studio 的 SQLite + FTS5 词库引擎，支持：
- 直接复用已有的外部 studio.db，或在插件数据目录中按需同步构建；
- 中英文混合 RAG 检索，为提示词优化子代理注入精准的二次元构图/服饰/光影词条；
- 本地画师、Danbooru 标签与双语词典搜索。
"""

from __future__ import annotations

import asyncio
import csv
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

import httpx
from astrbot.api import logger

UA = "Mozilla/5.0 (compatible; KuyoComfyFlow/2.13)"

ARTIST_URLS = (
    "https://raw.githubusercontent.com/ThetaCursed/Anima-Style-Explorer/main/Anima2B_Artist_Index_59k.txt",
    "https://cdn.jsdelivr.net/gh/ThetaCursed/Anima-Style-Explorer@main/Anima2B_Artist_Index_59k.txt",
)
DANBOORU_URLS = (
    "https://raw.githubusercontent.com/DominikDoom/a1111-sd-webui-tagcomplete/main/tags/danbooru.csv",
    "https://cdn.jsdelivr.net/gh/DominikDoom/a1111-sd-webui-tagcomplete@main/tags/danbooru.csv",
)
ARTIST_URL = ARTIST_URLS[0]
DANBOORU_URL = DANBOORU_URLS[0]
CODEX_BASE = "https://novelai.quicktagcloud.com/data/"
CODEX_SOURCES = (
    ("raven", "raven_composition"),
    ("composition_style", "composition_style"),
    ("jiegou", "jiegou_yuandian"),
    ("kisegaeningyou", "kisegaeningyou"),
    ("qianteng", "qianteng"),
)

STOP_WORDS_ZH = {
    "一个", "一位", "两个", "两人", "站在", "坐在", "穿着", "里面", "旁边",
    "画面", "风格", "氛围", "自然", "清晰", "细节", "构图", "一张", "帮我",
    "给我", "画个", "画一", "来张", "好看", "漂亮", "可爱",
    "少女", "女孩", "男孩", "男生", "女生", "少年", "人物", "角色",
}


def clean_nai_syntax(text: str) -> str:
    """清理 NovelAI 权重语法（如 1.2::tag::、{{tag}}），返回干净词条。"""
    s = re.sub(r"-?\d+(?:\.\d+)?::(.*?)::", r"\1", str(text or ""))
    s = s.replace("{{", "").replace("}}", "").replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", s).strip()


def _download_file(urls: str | tuple[str, ...], dest: Path, force: bool = False, timeout: int = 30) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and not force and dest.stat().st_size > 100:
        return dest
    candidates = (urls,) if isinstance(urls, str) else tuple(urls)
    last_exc: Exception | None = None
    with httpx.Client(
        timeout=httpx.Timeout(timeout),
        headers={"User-Agent": UA},
        follow_redirects=True,
        trust_env=True,
    ) as client:
        for url in candidates:
            try:
                resp = client.get(url)
                resp.raise_for_status()
                raw = resp.content
                if not raw:
                    raise ValueError(f"empty response from {url}")
                tmp = dest.with_suffix(dest.suffix + ".tmp")
                tmp.write_bytes(raw)
                tmp.replace(dest)
                return dest
            except Exception as exc:
                last_exc = exc
                continue
    if dest.exists() and dest.stat().st_size > 100:
        return dest
    raise RuntimeError(f"下载失败 {candidates[0]}: {last_exc}")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;

        CREATE TABLE IF NOT EXISTS artists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag TEXT NOT NULL UNIQUE,
            name_plain TEXT NOT NULL,
            rank_order INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag TEXT NOT NULL UNIQUE,
            tag_spaced TEXT NOT NULL,
            category INTEGER NOT NULL DEFAULT 0,
            post_count INTEGER NOT NULL DEFAULT 0,
            aliases TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS lexicon (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codex TEXT NOT NULL,
            zh TEXT NOT NULL,
            tags TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL DEFAULT '',
            negative TEXT NOT NULL DEFAULT '',
            rating TEXT NOT NULL DEFAULT ''
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS tags_fts USING fts5(
            tag_spaced, aliases, content='tags', content_rowid='id', tokenize='unicode61'
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS artists_fts USING fts5(
            name_plain, tag, content='artists', content_rowid='id', tokenize='unicode61'
        );
        """
    )
    conn.commit()


def import_artists(conn: sqlite3.Connection, path: Path) -> int:
    text = path.read_text(encoding="utf-8", errors="replace")
    rows: list[tuple[str, str, int]] = []
    rank = 0
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("@"):
            continue
        rank += 1
        plain = s.lstrip("@").replace(r"\(", "(").replace(r"\)", ")").strip()
        rows.append((s, plain, rank))

    conn.execute("DELETE FROM artists")
    conn.executemany(
        "INSERT OR IGNORE INTO artists(tag, name_plain, rank_order) VALUES (?, ?, ?)",
        rows,
    )
    conn.execute("INSERT INTO artists_fts(artists_fts) VALUES('rebuild')")
    conn.commit()
    return len(rows)


def import_danbooru(conn: sqlite3.Connection, path: Path) -> int:
    rows: list[tuple[str, str, int, int, str]] = []
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.reader(f)
        for rec in reader:
            if not rec or len(rec) < 3:
                continue
            tag = rec[0].strip()
            if not tag:
                continue
            try:
                cat = int(rec[1])
            except ValueError:
                cat = 0
            try:
                cnt = int(rec[2])
            except ValueError:
                cnt = 0
            aliases = rec[3].strip() if len(rec) > 3 else ""
            spaced = tag.replace("_", " ")
            rows.append((tag, spaced, cat, cnt, aliases))

    conn.execute("DELETE FROM tags")
    conn.executemany(
        "INSERT OR IGNORE INTO tags(tag, tag_spaced, category, post_count, aliases) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.execute("INSERT INTO tags_fts(tags_fts) VALUES('rebuild')")
    conn.commit()
    return len(rows)


def import_lexicon(conn: sqlite3.Connection, data_dir: Path, force: bool = False) -> int:
    rows: list[tuple[str, str, str, str, str, str, str]] = []
    for cid, remote_id in CODEX_SOURCES:
        dest = data_dir / "codex" / f"{remote_id}.json"
        try:
            _download_file(f"{CODEX_BASE}{remote_id}.json", dest, force=force)
            data = json.loads(dest.read_text(encoding="utf-8"))
            for e in data.get("entries") or []:
                zh = str(e.get("title") or "").strip()
                tags = str(e.get("tags") or "").strip()
                note = str(e.get("note") or "").strip()
                p = "/".join(str(x) for x in (e.get("path") or []))
                neg = str(e.get("negative") or "").strip()
                rat = str(e.get("rating") or "").strip()
                if zh or tags:
                    rows.append((cid, zh, tags, note, p, neg, rat))
        except Exception:
            continue

    if rows:
        conn.execute("DELETE FROM lexicon")
        conn.executemany(
            "INSERT INTO lexicon(codex, zh, tags, note, path, negative, rating) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    return len(rows)


class PromptKnowledgeBase:
    """封装本地 SQLite 提示词词库（画师 / Danbooru / 双语词典 RAG）。"""

    def __init__(self, data_dir: Path, custom_db_path: str = "") -> None:
        self.data_dir = Path(data_dir)
        self.raw_dir = self.data_dir / "prompt_studio_data"
        custom = str(custom_db_path or "").strip()
        self.db_path = Path(custom).expanduser() if custom else (self.data_dir / "prompt_studio.db")
        self._sync_lock = threading.Lock()
        self._bg_task: asyncio.Task[dict[str, Any]] | None = None
        self.syncing: bool = False
        self.last_error: str = ""

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def exists(self) -> bool:
        return self.db_path.is_file() and self.db_path.stat().st_size > 0

    def is_syncing(self) -> bool:
        if self.syncing:
            return True
        return self._bg_task is not None and not self._bg_task.done()

    def stats(self) -> dict[str, Any]:
        if not self.exists():
            return {
                "ready": False,
                "db_path": str(self.db_path),
                "artists": 0,
                "tags": 0,
                "lexicon": 0,
                "syncing": self.is_syncing(),
                "last_error": self.last_error,
            }
        conn = self._connect()
        try:
            init_schema(conn)
            artists = conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0]
            tags = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
            lexicon = conn.execute("SELECT COUNT(*) FROM lexicon").fetchone()[0]
            return {
                "ready": bool(artists or tags or lexicon),
                "db_path": str(self.db_path),
                "artists": artists,
                "tags": tags,
                "lexicon": lexicon,
                "syncing": self.is_syncing(),
                "last_error": self.last_error,
            }
        finally:
            conn.close()

    def sync_all(self, force: bool = False) -> dict[str, Any]:
        with self._sync_lock:
            self.syncing = True
            self.last_error = ""
            errors: list[str] = []
            n_artists = 0
            n_tags = 0
            n_lex = 0
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            try:
                init_schema(conn)
                try:
                    artist_file = _download_file(
                        ARTIST_URLS, self.raw_dir / "Anima2B_Artist_Index_59k.txt", force=force
                    )
                    n_artists = import_artists(conn, artist_file)
                except Exception as exc:
                    errors.append(f"artists: {exc}")

                try:
                    danbooru_file = _download_file(
                        DANBOORU_URLS, self.raw_dir / "danbooru.csv", force=force
                    )
                    n_tags = import_danbooru(conn, danbooru_file)
                except Exception as exc:
                    errors.append(f"danbooru: {exc}")

                try:
                    n_lex = import_lexicon(conn, self.raw_dir, force=force)
                except Exception as exc:
                    errors.append(f"lexicon: {exc}")

                ready = bool(n_artists or n_tags or n_lex)
                if errors:
                    self.last_error = "; ".join(errors)
                if not ready and errors:
                    raise RuntimeError(self.last_error)
                return {
                    "ready": ready,
                    "db_path": str(self.db_path),
                    "artists": n_artists,
                    "tags": n_tags,
                    "lexicon": n_lex,
                    "errors": errors,
                }
            finally:
                conn.close()
                self.syncing = False

    async def ensure_ready(self, *, force: bool = False) -> dict[str, Any]:
        """按需异步构建本地词库；并发调用共享同一次同步任务。"""
        if not force:
            st = await asyncio.to_thread(self.stats)
            if st.get("ready"):
                return st
        try:
            res = await asyncio.to_thread(self.sync_all, force)
            logger.info(
                "[ComfyUIDirect] 本地提示词词库同步完成: "
                f"artists={res.get('artists', 0)}, tags={res.get('tags', 0)}, lexicon={res.get('lexicon', 0)}"
            )
            return res
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning(f"[ComfyUIDirect] 本地提示词词库同步失败（将仅用家族指南）: {exc}")
            return await asyncio.to_thread(self.stats)

    def start_background_sync(self, *, force: bool = False) -> asyncio.Task[dict[str, Any]] | None:
        """在后台异步构建 prompt_studio.db（不阻塞启动或对话）。"""
        if not force and self.exists():
            try:
                if self.stats().get("ready"):
                    return None
            except Exception:
                pass
        if self._bg_task is not None and not self._bg_task.done():
            return self._bg_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._bg_task = loop.create_task(self.ensure_ready(force=force))
        return self._bg_task

    def search(self, query: str, scope: str = "all", limit: int = 20) -> dict[str, list[dict[str, Any]]]:
        q = str(query or "").strip()
        limit = max(1, min(60, int(limit or 20)))
        out: dict[str, list[dict[str, Any]]] = {"lexicon": [], "tags": [], "artists": []}
        if not self.exists():
            return out

        conn = self._connect()
        try:
            if scope in ("all", "lexicon"):
                if q:
                    like = f"%{q}%"
                    rows = conn.execute(
                        """
                        SELECT codex, zh, tags, note, path, negative, rating
                        FROM lexicon
                        WHERE zh LIKE ? OR tags LIKE ? OR note LIKE ? OR path LIKE ?
                        ORDER BY CASE WHEN zh = ? THEN 0 WHEN zh LIKE ? THEN 1 WHEN codex = 'raven' THEN 2 ELSE 3 END, id ASC
                        LIMIT ?
                        """,
                        (like, like, like, like, q, f"{q}%", limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT codex, zh, tags, note, path, negative, rating FROM lexicon WHERE codex IN ('composition_style', 'raven') LIMIT ?",
                        (limit,),
                    ).fetchall()
                out["lexicon"] = [
                    {
                        "codex": r["codex"],
                        "zh": r["zh"],
                        "tags": clean_nai_syntax(r["tags"]).replace("_", " "),
                        "raw_tags": r["tags"],
                        "note": r["note"],
                        "path": r["path"],
                        "negative": r["negative"],
                    }
                    for r in rows
                ]

            if scope in ("all", "tags"):
                if q:
                    fts_q = re.sub(r"[^\w\s]", " ", q.replace("_", " ")).strip()
                    rows = []
                    if fts_q and re.search(r"[a-zA-Z0-9]", fts_q):
                        terms = [f'"{t}"*' for t in fts_q.split() if t]
                        try:
                            rows = conn.execute(
                                """
                                SELECT t.tag, t.tag_spaced, t.category, t.post_count, t.aliases
                                FROM tags_fts f JOIN tags t ON t.id = f.rowid
                                WHERE tags_fts MATCH ?
                                ORDER BY t.post_count DESC
                                LIMIT ?
                                """,
                                (" ".join(terms), limit),
                            ).fetchall()
                        except sqlite3.OperationalError:
                            rows = []
                    if not rows:
                        like = f"%{q.replace('_', ' ')}%"
                        rows = conn.execute(
                            "SELECT tag, tag_spaced, category, post_count, aliases FROM tags WHERE tag_spaced LIKE ? OR aliases LIKE ? ORDER BY post_count DESC LIMIT ?",
                            (like, like, limit),
                        ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT tag, tag_spaced, category, post_count, aliases FROM tags ORDER BY post_count DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                out["tags"] = [dict(r) for r in rows]

            if scope in ("all", "artists"):
                if q:
                    clean_q = q.lstrip("@").strip()
                    like = f"%{clean_q}%"
                    rows = conn.execute(
                        "SELECT tag, name_plain, rank_order FROM artists WHERE name_plain LIKE ? OR tag LIKE ? ORDER BY rank_order ASC LIMIT ?",
                        (like, like, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT tag, name_plain, rank_order FROM artists ORDER BY rank_order ASC LIMIT ?",
                        (limit,),
                    ).fetchall()
                out["artists"] = [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return out
        finally:
            conn.close()
        return out

    def rag_lookup(self, idea: str, limit_lex: int = 10, limit_tags: int = 8) -> dict[str, list[dict[str, Any]]]:
        """根据中英文画面想法从本地词库召回精准的二次元参考词条。"""
        text = str(idea or "").strip()
        if not self.exists() or not text:
            return {"lexicon": [], "tags": []}

        zh_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", text)
        en_words = re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,}", text)

        tokens: list[str] = []
        for chunk in zh_chunks:
            if chunk not in STOP_WORDS_ZH and chunk not in tokens:
                tokens.append(chunk)
            if len(chunk) >= 3:
                for i in range(len(chunk) - 1):
                    bg = chunk[i : i + 2]
                    if bg not in STOP_WORDS_ZH and bg not in tokens:
                        tokens.append(bg)
        for w in en_words:
            wl = w.lower()
            if wl not in tokens:
                tokens.append(wl)

        tokens = tokens[:14]
        conn = self._connect()
        lex_hits: list[dict[str, Any]] = []
        seen_lex: set[tuple[str, str]] = set()
        tag_hits: list[dict[str, Any]] = []
        seen_tags: set[str] = set()

        try:
            for tok in tokens:
                if len(lex_hits) >= limit_lex:
                    break
                like = f"%{tok}%"
                rows = conn.execute(
                    """
                    SELECT codex, zh, tags, path
                    FROM lexicon
                    WHERE (zh = ? OR zh LIKE ?)
                      AND (path NOT LIKE '角色图鉴%' OR zh = ?)
                    ORDER BY
                        CASE WHEN zh = ? THEN 0 WHEN zh LIKE ? THEN 1 ELSE 2 END,
                        CASE WHEN codex IN ('raven', 'composition_style') THEN 0 ELSE 1 END,
                        length(zh) ASC
                    LIMIT 3
                    """,
                    (tok, like, tok, tok, f"{tok}%"),
                ).fetchall()
                for r in rows:
                    key = (r["zh"], r["tags"])
                    if key not in seen_lex and len(r["tags"]) <= 160:
                        seen_lex.add(key)
                        lex_hits.append(
                            {
                                "zh": r["zh"],
                                "tags": clean_nai_syntax(r["tags"]).replace("_", " "),
                                "path": r["path"],
                            }
                        )
                        if len(lex_hits) >= limit_lex:
                            break

            for w in en_words[:6]:
                if len(tag_hits) >= limit_tags:
                    break
                like = f"%{w.replace('_', ' ')}%"
                rows = conn.execute(
                    "SELECT tag_spaced, post_count FROM tags WHERE tag_spaced LIKE ? ORDER BY post_count DESC LIMIT 3",
                    (like,),
                ).fetchall()
                for r in rows:
                    t = r["tag_spaced"]
                    if t not in seen_tags:
                        seen_tags.add(t)
                        tag_hits.append({"tag": t, "post_count": r["post_count"]})
                        if len(tag_hits) >= limit_tags:
                            break
        except sqlite3.OperationalError:
            return {"lexicon": [], "tags": []}
        finally:
            conn.close()
        return {"lexicon": lex_hits, "tags": tag_hits}
