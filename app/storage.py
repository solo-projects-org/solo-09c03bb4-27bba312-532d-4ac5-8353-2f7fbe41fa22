# -*- coding: utf-8 -*-
"""SQLite 存储层。

并发与原子性约定：
- 一次保存（字幕 / 对应表 / 分段）必须在同一个写事务里提交，任一步失败都不留半套数据；
- meta.revision 是工作区版本号，保存时用「读取时的版本 + 条件写入」做乐观并发控制，
  版本不一致时由调用方重新读取、重新校验、重新切段后重试；
- 页面读取使用一个只读事务（SQLite 快照），保证字幕、对应表、分段来自同一版本；
- 数据库使用 WAL + synchronous=FULL：写事务提交前读者仍可看到旧版本，
  进程崩溃时未提交事务会在下次打开数据库时回滚，已提交数据保持可用。
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Iterator, List, Optional, Sequence, Tuple

from .alignment import Pair

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    l1_text TEXT NOT NULL DEFAULT '',
    l2_text TEXT NOT NULL DEFAULT '',
    n1 INTEGER NOT NULL DEFAULT 0,
    n2 INTEGER NOT NULL DEFAULT 0,
    pairs_text TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0,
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
    revision INTEGER NOT NULL DEFAULT 0,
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

# 忙等上限（秒）。写事务都很短，正常情况下不会等这么久。
BUSY_TIMEOUT_MS = 30_000
# 确认操作只等一小会儿写锁：保存/切段正在进行时，先让编辑操作快速返回可重试提示，
# 而不是把页面卡住几十秒。浏览与导出是纯读，不受写锁影响。
CONFIRM_BUSY_TIMEOUT_MS = 2_000


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """同一读取快照下的工作区状态。"""

    revision: int
    l1_text: str
    l2_text: str
    n1: int
    n2: int
    pairs_text: str
    pairs: Tuple[Pair, ...]


@dataclass(frozen=True)
class SavePlan:
    """一次保存要原子写入的完整状态。"""

    l1_text: str
    l2_text: str
    n1: int
    n2: int
    pairs_text: str
    pairs: Tuple[Pair, ...]
    segments: Tuple[dict, ...] = field(default_factory=tuple)


def get_db(path: str) -> sqlite3.Connection:
    """打开数据库连接。

    显式管理事务（isolation_level=None），避免 Python sqlite3 旧式隐式事务
    让多条 SELECT 落在不同快照上。
    """
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL 是持久化的数据库属性，由 init_db 设置一次即可；这里不再每个连接重复执行
    # （切换日志模式需要短时排他锁，高并发建连时反而可能失败）。
    # 已提交事务在断电/重启后仍可恢复。
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """兼容旧库：补齐 revision 列。

    多个 gunicorn worker 会同时执行；用「BEGIN IMMEDIATE + 列已存在则跳过 +
    锁冲突重试」处理并发，避免 duplicate column name 或 database is locked 打挂启动。
    """
    for attempt in range(5):
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            meta_cols = {row["name"] for row in conn.execute("PRAGMA table_info(meta)")}
            if "revision" not in meta_cols:
                conn.execute(
                    "ALTER TABLE meta ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
                )
            seg_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(segments)")
            }
            if "revision" not in seg_cols:
                conn.execute(
                    "ALTER TABLE segments ADD COLUMN revision "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute("COMMIT")
            return
        except sqlite3.OperationalError as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            message = str(exc).lower()
            if "duplicate column" in message:
                return  # 另一 worker 已完成迁移
            if "locked" in message or "busy" in message:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
    raise sqlite3.OperationalError("数据库迁移失败：无法获得写锁")


def init_db(path: str) -> None:
    conn = get_db(path)
    try:
        # WAL 允许读写并发：保存提交阶段不会挡住正在浏览/下载确认清单的读者。
        # 这是持久化属性，设置一次即可；多 worker 同时启动时冲突则重试。
        for attempt in range(5):
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if ("locked" in message or "busy" in message) and attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        for attempt in range(5):
            try:
                # executescript 会先提交可能存在的隐式事务，因此放在显式事务之外。
                conn.executescript(SCHEMA)
                break
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if ("locked" in message or "busy" in message) and attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


@contextlib.contextmanager
def read_snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """一个只读事务 = 一个 SQLite 快照。

    页面需要同时读取 meta / pairs / segments 时，全部放在这个上下文内，
    确保不会出现「字幕已换、分段还是旧版」的混合页面。
    """
    if conn.in_transaction:
        # 已经处于调用方事务中时直接复用，避免嵌套 BEGIN 报错。
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


def get_meta(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()


def load_snapshot(conn: sqlite3.Connection) -> WorkspaceSnapshot:
    """读取当前工作区快照（调用方应包在 read_snapshot 中）。"""
    meta = get_meta(conn)
    if meta is None:
        raise RuntimeError("meta 表缺少单文档记录")
    pairs = tuple(
        (row["l1_no"], row["l2_no"])
        for row in conn.execute("SELECT l1_no, l2_no FROM pairs ORDER BY id")
    )
    return WorkspaceSnapshot(
        revision=int(meta["revision"]),
        l1_text=meta["l1_text"],
        l2_text=meta["l2_text"],
        n1=int(meta["n1"]),
        n2=int(meta["n2"]),
        pairs_text=meta["pairs_text"],
        pairs=pairs,
    )


def _insert_segments(
    conn: sqlite3.Connection, segments: Sequence[dict], revision: int
) -> None:
    """写入分段明细。独立成函数，便于测试注入失败验证事务回滚。"""
    conn.executemany(
        "INSERT INTO segments (revision, seg_no, l1_lo, l1_hi, l2_lo, l2_hi, "
        "pairs_json, fingerprint, l1_text, l2_text, confirmed, confirmed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)",
        [
            (
                revision,
                seg["seg_no"],
                seg["l1_lo"],
                seg["l1_hi"],
                seg["l2_lo"],
                seg["l2_hi"],
                json.dumps(list(seg["pairs"]), ensure_ascii=False),
                seg["fingerprint"],
                seg["l1_text"],
                seg["l2_text"],
            )
            for seg in segments
        ],
    )


def apply_workspace(
    conn: sqlite3.Connection, expected_revision: int, plan: SavePlan
) -> bool:
    """原子应用一次保存。

    返回 True 表示已提交；返回 False 表示读取快照后已有别的保存先提交，
    本次未写入任何数据，调用方应重新读取、重算后重试。
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        # 拿不到写锁（数据库忙）时视为并发冲突，交给上层提示重试。
        return False
    try:
        row = conn.execute("SELECT revision FROM meta WHERE id = 1").fetchone()
        if row is None or int(row["revision"]) != expected_revision:
            conn.execute("ROLLBACK")
            return False

        revision = expected_revision + 1
        conn.execute(
            "UPDATE meta SET l1_text = ?, l2_text = ?, n1 = ?, n2 = ?, "
            "pairs_text = ?, revision = ?, updated_at = datetime('now') WHERE id = 1",
            (
                plan.l1_text,
                plan.l2_text,
                plan.n1,
                plan.n2,
                plan.pairs_text,
                revision,
            ),
        )
        conn.execute("DELETE FROM pairs")
        conn.executemany(
            "INSERT INTO pairs (l1_no, l2_no) VALUES (?, ?)",
            [(a, b) for a, b in plan.pairs],
        )
        conn.execute("DELETE FROM segments")
        _insert_segments(conn, plan.segments, revision)
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def list_segments(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute("SELECT * FROM segments ORDER BY seg_no").fetchall()


def confirm_segment_atomic(
    conn: sqlite3.Connection,
    segment_id: int,
    fingerprint: str,
    attempts: int = 4,
    busy_timeout_ms: Optional[int] = None,
) -> Tuple[str, Optional[sqlite3.Row]]:
    """在写事务中完成「读段 -> 校验指纹 -> 确认」。

    返回 (结果, 段行)：
    - ("confirmed", row)：本次确认成功；
    - ("already", row)：之前已确认，状态不变；
    - ("rejected", None)：段已变化/不存在，旧页面不允许确认；
    - ("busy", None)：另一保存事务正在提交，稍后重试即可，本次未改动数据。
    """
    if busy_timeout_ms is None:
        busy_timeout_ms = CONFIRM_BUSY_TIMEOUT_MS
    conn.execute("PRAGMA busy_timeout = %d" % busy_timeout_ms)
    try:
        for attempt in range(attempts):
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                if attempt + 1 < attempts:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                return "busy", None
            try:
                row = conn.execute(
                    "SELECT * FROM segments WHERE id = ?", (segment_id,)
                ).fetchone()
                if row is not None and row["fingerprint"] == fingerprint:
                    target = row
                else:
                    # 旧页面：段表已重建，但内容完全一致的段仍可按指纹匹配后确认。
                    target = conn.execute(
                        "SELECT * FROM segments WHERE fingerprint = ?", (fingerprint,)
                    ).fetchone()
                if target is None:
                    conn.execute("ROLLBACK")
                    return "rejected", None
                if target["confirmed"]:
                    conn.execute("COMMIT")
                    return "already", target
                conn.execute(
                    "UPDATE segments SET confirmed = 1, confirmed_at = datetime('now') "
                    "WHERE id = ? AND confirmed = 0",
                    (target["id"],),
                )
                conn.execute("COMMIT")
                return "confirmed", target
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    finally:
        conn.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)


def confirmed_segments(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM segments WHERE confirmed = 1 ORDER BY seg_no"
    ).fetchall()


def reset_all(conn: sqlite3.Connection) -> None:
    """清空工作区，与其它保存一样在单个写事务中完成。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        meta = conn.execute("SELECT revision FROM meta WHERE id = 1").fetchone()
        revision = int(meta["revision"]) + 1 if meta is not None else 1
        conn.execute("DELETE FROM pairs")
        conn.execute("DELETE FROM segments")
        conn.execute(
            "UPDATE meta SET l1_text = '', l2_text = '', n1 = 0, n2 = 0, "
            "pairs_text = '', revision = ?, updated_at = datetime('now') WHERE id = 1",
            (revision,),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def split_subtitle_text(text: str) -> List[str]:
    """按行拆分字幕，去除整行首尾空白，丢弃完全空白的行。"""
    return [line.strip() for line in text.splitlines() if line.strip()]
