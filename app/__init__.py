# -*- coding: utf-8 -*-
"""Flask 应用：双语字幕对应关系编校与分段确认。"""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import time

from flask import (
    Flask, Response, flash, redirect, render_template, request, url_for,
)

from . import storage
from .alignment import build_segments, parse_pairs, pending_lines, validate_pairs
from .sample_data import sample_payload

# 保存时若遇到并发修改，最多重读并重算多少次；仍失败则提示用户稍后重试。
MAX_SAVE_ATTEMPTS = 5


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    app.config["DB_PATH"] = db_path or os.environ.get(
        "DB_PATH", os.path.join(os.getcwd(), "data", "align.db")
    )
    db_dir = os.path.dirname(app.config["DB_PATH"])
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    storage.init_db(app.config["DB_PATH"])

    def db() -> sqlite3.Connection:
        return storage.get_db(app.config["DB_PATH"])

    def transact(build_plan, failure_message: str):
        """读取快照 -> 计算新状态 -> 原子提交；冲突时重读重算。

        build_plan(snapshot) 返回 (SavePlan 或 None, 结果类别, 消息列表)。
        - 计算成功：在写事务里以读取时的 revision 做条件提交；
        - revision 已变化（另一窗口先保存）：重新读取包含最新字幕/对应表的快照再算；
        - 业务校验失败：先复查 revision，若期间工作区已被并发修改则重新计算，
          否则把错误整批返回，不写入任何数据。
        这样不会把「旧行号的对应」与「新字幕」拼在一起保存。
        """
        last_error = None
        for _ in range(MAX_SAVE_ATTEMPTS):
            conn = db()
            try:
                with storage.read_snapshot(conn):
                    snapshot = storage.load_snapshot(conn)
                plan, category, messages = build_plan(snapshot)
                if plan is None:
                    # 校验期间是否有别的窗口提交过？有则按最新状态重算。
                    with storage.read_snapshot(conn):
                        latest = storage.load_snapshot(conn)
                    if latest.revision != snapshot.revision:
                        last_error = "检测到另一窗口正在同时保存，已重新读取并重算。"
                        continue
                    for msg in messages:
                        flash(msg, category)
                    return redirect(url_for("index"))
                if storage.apply_workspace(conn, snapshot.revision, plan):
                    for msg in messages:
                        flash(msg, category)
                    return redirect(url_for("index"))
                last_error = "检测到另一窗口正在同时保存，已重新读取并重算。"
                time.sleep(0.02)
            except sqlite3.OperationalError:
                last_error = "数据库暂时繁忙，本次保存未生效。"
                time.sleep(0.05)
            except Exception:
                # 写入中途出错：apply_workspace 已回滚整个事务，旧数据仍可用。
                app.logger.exception("保存工作区失败")
                flash(
                    "保存失败，本次修改未生效；原字幕、对应表、分段与确认清单均已保留。",
                    "error",
                )
                return redirect(url_for("index"))
            finally:
                conn.close()
        flash(f"{failure_message} 原字幕、对应表、分段与确认清单均未改变。", "error")
        flash(last_error or "并发修改频繁，请稍后重试。", "error")
        return redirect(url_for("index"))

    @app.after_request
    def set_security_headers(resp: Response) -> Response:
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.route("/", methods=["GET"])
    def index():
        conn = db()
        try:
            # 整页只读一个事务：字幕、对应表、分段、确认状态来自同一快照。
            with storage.read_snapshot(conn):
                meta = storage.get_meta(conn)
                lines1 = storage.split_subtitle_text(meta["l1_text"])
                lines2 = storage.split_subtitle_text(meta["l2_text"])
                n1, n2 = len(lines1), len(lines2)
                seg_rows = storage.list_segments(conn)

                covered1 = [False] * (n1 + 1)
                covered2 = [False] * (n2 + 1)
                segments = []
                for row in seg_rows:
                    seg = dict(row)
                    seg["pairs"] = json.loads(row["pairs_json"])
                    segments.append(seg)
                    for i in range(seg["l1_lo"], seg["l1_hi"] + 1):
                        if 1 <= i <= n1:
                            covered1[i] = True
                    for i in range(seg["l2_lo"], seg["l2_hi"] + 1):
                        if 1 <= i <= n2:
                            covered2[i] = True
                pending1 = [i for i in range(1, n1 + 1) if not covered1[i]]
                pending2 = [i for i in range(1, n2 + 1) if not covered2[i]]
                confirmed_count = sum(1 for s in segments if s["confirmed"])
                revision = meta["revision"]

            return render_template(
                "index.html",
                meta=meta,
                revision=revision,
                lines1=lines1,
                lines2=lines2,
                segments=segments,
                pending1=pending1,
                pending2=pending2,
                confirmed_count=confirmed_count,
                total_count=len(segments),
                has_data=(n1 > 0 or n2 > 0),
            )
        finally:
            conn.close()

    @app.route("/import", methods=["POST"])
    def import_subtitles():
        l1_text = request.form.get("l1_text", "")
        l2_text = request.form.get("l2_text", "")
        lines1 = storage.split_subtitle_text(l1_text)
        lines2 = storage.split_subtitle_text(l2_text)
        if not lines1 or not lines2:
            flash("两侧字幕都至少需要一行非空内容，未保存任何修改。", "error")
            return redirect(url_for("index"))

        def build_plan(snapshot):
            # 旧对应以「对应表实际生效值」为准；重试时会读到并发窗口写入的新对应。
            pairs = list(snapshot.pairs)
            errors = validate_pairs(pairs, len(lines1), len(lines2))
            if errors:
                # 旧对应对新字幕越界：整批退回，保留旧工作区（含旧确认清单）。
                messages = [
                    "新字幕未保存：现有对应关系在新字幕中存在无效行号，"
                    "请先修正对应关系或清空后再导入。"
                ] + errors[:10]
                return None, "error", messages

            segments = build_segments(pairs, lines1, lines2) if pairs else []
            if pairs:
                message = (
                    f"字幕已更新（左 {len(lines1)} 行 / 右 {len(lines2)} 行），"
                    "对应关系保留；内容有变化，所有段需重新确认。"
                )
            else:
                message = (
                    f"字幕已保存（左 {len(lines1)} 行 / 右 {len(lines2)} 行），"
                    "请填写对应关系。"
                )
            plan = storage.SavePlan(
                l1_text=l1_text,
                l2_text=l2_text,
                n1=len(lines1),
                n2=len(lines2),
                pairs_text=snapshot.pairs_text,
                pairs=tuple(pairs),
                segments=tuple(segments),
            )
            return plan, "info", [message]

        return transact(build_plan, "字幕未保存：并发修改频繁，请稍后重试。")

    @app.route("/pairs", methods=["POST"])
    def submit_pairs():
        pairs_text = request.form.get("pairs_text", "")
        pairs, parse_errors = parse_pairs(pairs_text)

        def build_plan(snapshot):
            # 每次都从最新字幕切段，避免「对应表已换、字幕是旧版」的混搭。
            lines1 = storage.split_subtitle_text(snapshot.l1_text)
            lines2 = storage.split_subtitle_text(snapshot.l2_text)
            n1, n2 = len(lines1), len(lines2)
            if n1 == 0 or n2 == 0:
                return None, "error", ["请先粘贴并保存两侧字幕，再提交对应关系。"]

            errors = parse_errors + validate_pairs(pairs, n1, n2)
            if errors:
                # 无效对应整批退回：旧对应、旧段与已确认清单全部保留。
                messages = ["对应关系整批退回，未改动现有数据，仍可下载原确认清单。"]
                return None, "error", messages + errors[:15]

            segments = build_segments(pairs, lines1, lines2)
            p1, p2 = pending_lines(segments, n1, n2)
            plan = storage.SavePlan(
                l1_text=snapshot.l1_text,
                l2_text=snapshot.l2_text,
                n1=n1,
                n2=n2,
                pairs_text=pairs_text,
                pairs=tuple(pairs),
                segments=tuple(segments),
            )
            message = (
                f"对应关系已整表替换：{len(pairs)} 条对应，切出 {len(segments)} 个双语段；"
                f"待对齐行：左侧 {len(p1)} 行、右侧 {len(p2)} 行。所有段需重新确认。"
            )
            return plan, "info", [message]

        return transact(build_plan, "对应关系未保存：并发修改频繁，请稍后重试。")

    @app.route("/segments/<int:segment_id>/confirm", methods=["POST"])
    def confirm_segment(segment_id: int):
        fingerprint = request.form.get("fingerprint", "")
        conn = db()
        try:
            outcome, target = storage.confirm_segment_atomic(
                conn, segment_id, fingerprint
            )
            if outcome == "rejected":
                flash(
                    "该段的两侧行号范围或段内对应已经变化（或已不存在），"
                    "旧页面不能确认，请刷新页面后重新审核。",
                    "error",
                )
                return redirect(url_for("index"))
            if outcome == "busy":
                flash(
                    "另一窗口正在保存字幕或重新切段，本次确认未生效；"
                    "请稍后再点一次「确认本段」。",
                    "error",
                )
                return redirect(url_for("index"))
            if outcome == "already":
                flash(f"第 {target['seg_no']} 段此前已确认，状态保持不变。", "info")
            else:
                flash(f"第 {target['seg_no']} 段已确认。", "info")
            return redirect(url_for("index"))
        finally:
            conn.close()

    @app.route("/export.csv")
    def export_csv():
        conn = db()
        try:
            # 与页面读取一致：确认清单来自单个快照读完即定，不会读到半套保存。
            with storage.read_snapshot(conn):
                rows = storage.confirmed_segments(conn)
                buf = io.StringIO()
                buf.write("﻿")  # UTF-8 BOM，方便 Excel 直接打开
                writer = csv.writer(buf)
                writer.writerow(
                    ["段号", "左侧行号范围", "右侧行号范围", "左侧文本", "右侧文本", "确认时间"]
                )
                for row in rows:
                    writer.writerow(
                        [
                            row["seg_no"],
                            f"{row['l1_lo']}-{row['l1_hi']}",
                            f"{row['l2_lo']}-{row['l2_hi']}",
                            row["l1_text"],
                            row["l2_text"],
                            row["confirmed_at"] or "",
                        ]
                    )
            resp = Response(buf.getvalue(), mimetype="text/csv; charset=utf-8")
            resp.headers["Content-Disposition"] = (
                "attachment; filename=confirmed_segments.csv"
            )
            return resp
        finally:
            conn.close()

    @app.route("/sample", methods=["POST"])
    def load_sample():
        payload = sample_payload()
        lines1 = storage.split_subtitle_text(payload["l1_text"])
        lines2 = storage.split_subtitle_text(payload["l2_text"])
        pairs, errors = parse_pairs(payload["pairs_text"])
        assert not errors

        def build_plan(snapshot):
            segments = build_segments(pairs, lines1, lines2)
            plan = storage.SavePlan(
                l1_text=payload["l1_text"],
                l2_text=payload["l2_text"],
                n1=len(lines1),
                n2=len(lines2),
                pairs_text=payload["pairs_text"],
                pairs=tuple(pairs),
                segments=tuple(segments),
            )
            return (
                plan,
                "info",
                ["样例已载入，可直接体验分段、确认、改对应重审与 CSV 下载。"],
            )

        return transact(build_plan, "样例载入失败：并发修改频繁，请稍后重试。")

    @app.route("/reset", methods=["POST"])
    def reset():
        conn = db()
        try:
            storage.reset_all(conn)
            flash("工作区已清空。", "info")
            return redirect(url_for("index"))
        finally:
            conn.close()

    return app
