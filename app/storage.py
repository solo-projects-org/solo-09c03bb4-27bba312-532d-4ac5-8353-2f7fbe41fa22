# -*- coding: utf-8 -*-
"""SQLite 存储层。

表结构：
- meta    ：单文档工作区的两侧字幕行数与当前对应关系原文
- pairs   ：当前生效的对应关系（整表替换）
- segments：最近一次有效计算出的段、指纹与确认状态、确认时文本快照
"""
from __future__ import annotations

import json
import sqlite3
from typing import List, Optional, Sequence, Tuple

from .alignment import Pair

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    l1_text TEXT NOT NULL DEFAULT '',
    l2_text TEXT NOT NULL DEFAULT '',
    n1 INTEGER NOT NULL DEFAULT 0,
    n2 INTEGER NOT NULL DEFAULT 0,
    pairs_text TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT OR IGNORE INTO meta (id, l1_text, l2_text) VALUES (1, '', '');

CREATE TABLE IF NOT EXISTS pairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    l1_no INTEGER NOT NULL,
    l2_no INTEGER NOT NULL,
    UNIQUE (l1_no, l2_no)
);

CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seg_no INTEGER NOT NULL,
    l1_lo INTEGER NOT NULL,
    l1_hi INTEGER NOT NULL,
    l2_lo INTEGER NOT NULL,
    l2_hi INTEGER NOT NULL,
    pairs_json TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    l1_text TEXT NOT NULL,
    l2_text TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    confirmed_at TEXT
);
"""


def get_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(path: str) -> None:
    conn = get_db(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()


def update_subtitles(conn: sqlite3.Connection, l1_lines: Sequence[str],
                     l2_lines: Sequence[str], l1_text: str, l2_text: str) -> None:
    """整表替换两侧字幕，并清空段确认（对应关系保留，由调用方保证仍有效）。"""
    conn.execute(
        "UPDATE meta SET l1_text = ?, l2_text = ?, n1 = ?, n2 = ?, "
        "updated_at = datetime('now') WHERE id = 1",
        (l1_text, l2_text, len(l1_lines), len(l2_lines)),
    )
    conn.execute("DELETE FROM segments")
    conn.commit()


def replace_pairs(conn: sqlite3.Connection, pairs: Sequence[Pair], pairs_text: str) -> None:
    """整表替换对应关系，并使所有段回到待确认状态。"""
    conn.execute("DELETE FROM pairs")
    conn.executemany(
        "INSERT INTO pairs (l1_no, l2_no) VALUES (?, ?)",
        [(a, b) for a, b in pairs],
    )
    conn.execute(
        "UPDATE meta SET pairs_text = ?, updated_at = datetime('now') WHERE id = 1",
        (pairs_text,),
    )
    conn.execute("DELETE FROM segments")
    conn.commit()


def save_segments(conn: sqlite3.Connection, segments: Sequence[dict]) -> None:
    conn.execute("DELETE FROM segments")
    conn.executemany(
        "INSERT INTO segments (seg_no, l1_lo, l1_hi, l2_lo, l2_hi, pairs_json, "
        "fingerprint, l1_text, l2_text, confirmed, confirmed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)",
        [
            (
                seg["seg_no"], seg["l1_lo"], seg["l1_hi"], seg["l2_lo"], seg["l2_hi"],
                json.dumps(seg["pairs"], ensure_ascii=False),
                seg["fingerprint"], seg["l1_text"], seg["l2_text"],
            )
            for seg in segments
        ],
    )
    conn.commit()


def list_segments(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute("SELECT * FROM segments ORDER BY seg_no").fetchall()


def find_segment_by_fingerprint(conn: sqlite3.Connection, fingerprint: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM segments WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()


def confirm_segment(conn: sqlite3.Connection, segment_id: int) -> None:
    conn.execute(
        "UPDATE segments SET confirmed = 1, confirmed_at = datetime('now') WHERE id = ?",
        (segment_id,),
    )
    conn.commit()


def confirmed_segments(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM segments WHERE confirmed = 1 ORDER BY seg_no"
    ).fetchall()


def reset_all(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM pairs")
    conn.execute("DELETE FROM segments")
    conn.execute(
        "UPDATE meta SET l1_text = '', l2_text = '', n1 = 0, n2 = 0, "
        "pairs_text = '', updated_at = datetime('now') WHERE id = 1"
    )
    conn.commit()


def split_subtitle_text(text: str) -> List[str]:
    """按行拆分字幕，去除整行首尾空白，丢弃完全空白的行。"""
    return [line.strip() for line in text.splitlines() if line.strip()]
