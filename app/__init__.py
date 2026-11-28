# -*- coding: utf-8 -*-
"""Flask 应用：双语字幕对应关系编校与分段确认。"""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3

from flask import (
    Flask, Response, flash, redirect, render_template, request, url_for,
)

from . import storage
from .alignment import build_segments, parse_pairs, pending_lines, validate_pairs
from .sample_data import sample_payload


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    app.config["DB_PATH"] = db_path or os.environ.get(
        "DB_PATH", os.path.join(os.getcwd(), "data", "align.db")
    )
    os.makedirs(os.path.dirname(app.config["DB_PATH"]), exist_ok=True)
    storage.init_db(app.config["DB_PATH"])

    def db() -> sqlite3.Connection:
        return storage.get_db(app.config["DB_PATH"])

    @app.after_request
    def set_security_headers(resp: Response) -> Response:
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.route("/", methods=["GET"])
    def index():
        conn = db()
        try:
            meta = storage.get_meta(conn)
            n1, n2 = meta["n1"], meta["n2"]
            lines1 = storage.split_subtitle_text(meta["l1_text"])
            lines2 = storage.split_subtitle_text(meta["l2_text"])
            seg_rows = storage.list_segments(conn)

            covered1 = [False] * (n1 + 1)
            covered2 = [False] * (n2 + 1)
            segments = []
            for row in seg_rows:
                seg = dict(row)
                seg["pairs"] = json.loads(row["pairs_json"])
                segments.append(seg)
                for i in range(row["l1_lo"], row["l1_hi"] + 1):
                    covered1[i] = True
                for i in range(row["l2_lo"], row["l2_hi"] + 1):
                    covered2[i] = True
            pending1 = [i for i in range(1, n1 + 1) if not covered1[i]]
            pending2 = [i for i in range(1, n2 + 1) if not covered2[i]]
            confirmed_count = sum(1 for s in segments if s["confirmed"])

            return render_template(
                "index.html",
                meta=meta,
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

        conn = db()
        try:
            meta = storage.get_meta(conn)
            existing_pairs, _ = parse_pairs(meta["pairs_text"] or "")
            errors = validate_pairs(existing_pairs, len(lines1), len(lines2))
            if errors:
                # 旧对应在新字幕里出现不存在的行号：整批退回，保留旧工作区。
                flash(
                    "新字幕未保存：现有对应关系在新字幕中存在无效行号，"
                    "请先修正对应关系或清空后再导入。",
                    "error",
                )
                for msg in errors[:10]:
                    flash(msg, "error")
                return redirect(url_for("index"))

            storage.update_subtitles(conn, lines1, lines2, l1_text, l2_text)
            if existing_pairs:
                segments = build_segments(existing_pairs, lines1, lines2)
                storage.save_segments(conn, segments)
                flash(
                    f"字幕已更新（左 {len(lines1)} 行 / 右 {len(lines2)} 行），"
                    "对应关系保留；内容有变化，所有段需重新确认。",
                    "info",
                )
            else:
                flash(
                    f"字幕已保存（左 {len(lines1)} 行 / 右 {len(lines2)} 行），"
                    "请填写对应关系。",
                    "info",
                )
            return redirect(url_for("index"))
        finally:
            conn.close()

    @app.route("/pairs", methods=["POST"])
    def submit_pairs():
        pairs_text = request.form.get("pairs_text", "")
        conn = db()
        try:
            meta = storage.get_meta(conn)
            n1, n2 = meta["n1"], meta["n2"]
            if n1 == 0 or n2 == 0:
                flash("请先粘贴并保存两侧字幕，再提交对应关系。", "error")
                return redirect(url_for("index"))

            lines1 = storage.split_subtitle_text(meta["l1_text"])
            lines2 = storage.split_subtitle_text(meta["l2_text"])
            pairs, parse_errors = parse_pairs(pairs_text)
            range_errors = validate_pairs(pairs, n1, n2)
            errors = parse_errors + range_errors
            if errors:
                # 无效对应整批退回：旧对应、旧段与已确认清单全部保留。
                # 用 303 重定向（而非 400 状态码），确保 flash 提示经 PRG 正常展示。
                flash("对应关系整批退回，未改动现有数据，仍可下载原确认清单。", "error")
                for msg in errors[:15]:
                    flash(msg, "error")
                return redirect(url_for("index"))

            storage.replace_pairs(conn, pairs, pairs_text)
            segments = build_segments(pairs, lines1, lines2)
            storage.save_segments(conn, segments)
            p1, p2 = pending_lines(segments, n1, n2)
            flash(
                f"对应关系已整表替换：{len(pairs)} 条对应，切出 {len(segments)} 个双语段；"
                f"待对齐行：左侧 {len(p1)} 行、右侧 {len(p2)} 行。所有段需重新确认。",
                "info",
            )
            return redirect(url_for("index"))
        finally:
            conn.close()

    @app.route("/segments/<int:segment_id>/confirm", methods=["POST"])
    def confirm_segment(segment_id: int):
        fingerprint = request.form.get("fingerprint", "")
        conn = db()
        try:
            row = conn.execute(
                "SELECT * FROM segments WHERE id = ?", (segment_id,)
            ).fetchone()
            if row is not None and row["fingerprint"] == fingerprint:
                # 现行页面、段未变：直接确认
                target = row
            else:
                # 旧页面：段已被修订重建，按指纹寻找内容完全一致、一直未变的段
                target = storage.find_segment_by_fingerprint(conn, fingerprint)
                if target is None:
                    flash(
                        "该段的两侧行号范围或段内对应已经变化（或已不存在），"
                        "旧页面不能确认，请刷新页面后重新审核。",
                        "error",
                    )
                    return redirect(url_for("index"))
            if target["confirmed"]:
                flash(f"第 {target['seg_no']} 段此前已确认，状态保持不变。", "info")
            else:
                storage.confirm_segment(conn, target["id"])
                flash(f"第 {target['seg_no']} 段已确认。", "info")
            return redirect(url_for("index"))
        finally:
            conn.close()

    @app.route("/export.csv")
    def export_csv():
        conn = db()
        try:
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
        conn = db()
        try:
            lines1 = storage.split_subtitle_text(payload["l1_text"])
            lines2 = storage.split_subtitle_text(payload["l2_text"])
            pairs, errors = parse_pairs(payload["pairs_text"])
            assert not errors
            storage.update_subtitles(
                conn, lines1, lines2, payload["l1_text"], payload["l2_text"]
            )
            storage.replace_pairs(conn, pairs, payload["pairs_text"])
            segments = build_segments(pairs, lines1, lines2)
            storage.save_segments(conn, segments)
            flash("样例已载入，可直接体验分段、确认、改对应重审与 CSV 下载。", "info")
            return redirect(url_for("index"))
        finally:
            conn.close()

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
