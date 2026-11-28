# -*- coding: utf-8 -*-
"""算法单元测试 + Flask 端到端流程测试（标准库 unittest，无需第三方依赖）。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import storage  # noqa: E402
from app.alignment import (  # noqa: E402
    build_segments, parse_pairs, pending_lines, segment_fingerprint, validate_pairs,
)


L1 = [f"左{i}" for i in range(1, 11)]
L2 = [f"右{i}" for i in range(1, 11)]


class ParseTests(unittest.TestCase):
    def test_separators_and_comments_and_dedup(self):
        raw = "# 注释\n1, 2\n3\t4\n5: 6\n7 -> 8\n9 10\n1,2\n\n"
        pairs, errors = parse_pairs(raw)
        self.assertEqual(errors, [])
        self.assertEqual(pairs, [(1, 2), (3, 4), (5, 6), (7, 8), (9, 10)])

    def test_bad_lines_and_zero(self):
        pairs, errors = parse_pairs("1\n1,2,3\n0,1\n-2,3")
        # "-2,3" 中提取出数字 2 和 3，是合法行号对；其余三行报错
        self.assertEqual(pairs, [(2, 3)])
        self.assertEqual(len(errors), 3)

    def test_validate_range(self):
        errors = validate_pairs([(10, 1), (1, 10)], 9, 9)
        self.assertEqual(len(errors), 2)
        self.assertEqual(validate_pairs([(1, 1)], 9, 9), [])


class SegmentAlgorithmTests(unittest.TestCase):
    def test_fine_grained_ordered_pairs(self):
        # 顺序一致、互不重叠 -> 每对独立成段（尽可能细）
        pairs = [(1, 1), (2, 2), (3, 3)]
        segs = build_segments(pairs, L1, L2)
        self.assertEqual(len(segs), 3)
        self.assertEqual([(s["l1_lo"], s["l2_lo"]) for s in segs], [(1, 1), (2, 2), (3, 3)])

    def test_one_to_many_and_many_to_one(self):
        pairs = [(1, 1), (2, 2), (2, 3), (3, 3), (4, 4)]
        segs = build_segments(pairs, L1, L2)
        # (2,2)(2,3)(3,3) 共享行号，连通为一段，覆盖左2-3、右2-3
        self.assertEqual(len(segs), 3)
        mid = segs[1]
        self.assertEqual((mid["l1_lo"], mid["l1_hi"]), (2, 3))
        self.assertEqual((mid["l2_lo"], mid["l2_hi"]), (2, 3))
        self.assertEqual(mid["pairs"], [(2, 2), (2, 3), (3, 3)])

    def test_crossing_pairs_force_merge(self):
        # 两个分量右侧顺序反转：(1,2) 与 (2,1) 必须合并成同一段
        pairs = [(1, 2), (2, 1), (3, 3)]
        segs = build_segments(pairs, L1, L2)
        self.assertEqual(len(segs), 2)
        self.assertEqual(
            (segs[0]["l1_lo"], segs[0]["l1_hi"], segs[0]["l2_lo"], segs[0]["l2_hi"]),
            (1, 2, 1, 2),
        )

    def test_overlapping_range_merges_and_pending(self):
        pairs = [(1, 1), (3, 3), (3, 4), (5, 4)]
        segs = build_segments(pairs, L1, L2)
        # 分量 A=(1,1)；分量 B=(3,3)(3,4)(5,4) 覆盖左3-5、右3-4
        self.assertEqual(len(segs), 2)
        self.assertEqual((segs[1]["l1_lo"], segs[1]["l1_hi"]), (3, 5))
        self.assertEqual((segs[1]["l2_lo"], segs[1]["l2_hi"]), (3, 4))
        p1, p2 = pending_lines(segs, len(L1), len(L2))
        # 左2 在两段之间；左6-10 在所有段之后 -> 均为待对齐
        self.assertEqual(p1, [2, 6, 7, 8, 9, 10])
        self.assertEqual(p2, [2, 5, 6, 7, 8, 9, 10])

    def test_fingerprint_changes_with_text_range_or_pairs(self):
        pairs = [(1, 1), (2, 2)]
        base = build_segments(pairs, L1, L2)[0]
        same_text = build_segments(pairs, L1, L2)[0]
        self.assertEqual(base["fingerprint"], same_text["fingerprint"])

        changed_text = build_segments(pairs, ["不同"] + L1[1:], L2)[0]
        self.assertNotEqual(base["fingerprint"], changed_text["fingerprint"])

        changed_pairs = build_segments([(1, 1), (2, 1)], L1, L2)[0]
        self.assertNotEqual(base["fingerprint"], changed_pairs["fingerprint"])

        # 手动验证：范围变化同样改变指纹（即使改回原样，指纹值本身不变，
        # 但业务层每次修订都会清空确认状态，因此改回也必须重审）
        fp = segment_fingerprint(1, 1, 1, 1, [(1, 1)], [L1[0]], [L2[0]])
        fp2 = segment_fingerprint(1, 2, 1, 1, [(1, 1)], L1[:2], [L2[0]])
        self.assertNotEqual(fp, fp2)

    def test_segment_text_covers_full_range(self):
        # 段覆盖首末行之间的全部行，包括未参与对应的中间行
        pairs = [(1, 1), (3, 3)]
        segs = build_segments(pairs, L1, L2)
        self.assertEqual(len(segs), 2)
        # 两段之间左2、右2 是待对齐
        p1, p2 = pending_lines(segs, len(L1), len(L2))
        self.assertEqual(p1, [2] + list(range(4, 11)))
        self.assertEqual(p2, [2] + list(range(4, 11)))

    def test_merge_chain_keeps_both_sides_ordered_and_disjoint(self):
        # 合并后右侧区间向左扩张，可能追上更早的段，必须继续回并，
        # 否则会留下两侧顺序倒挂、区间重叠的段。
        # A(左1↔右5)、B(左2↔右6)、C(左3↔右1)：C 并入 B 后右侧变 1–6，与 A 重叠。
        pairs = [(1, 5), (2, 6), (3, 1)]
        segs = build_segments(pairs, L1, L2)
        self.assertEqual(len(segs), 1)
        self.assertEqual(
            (segs[0]["l1_lo"], segs[0]["l1_hi"], segs[0]["l2_lo"], segs[0]["l2_hi"]),
            (1, 3, 1, 6),
        )

        # 一般不变式：任意分段结果在两侧都不重叠、顺序一致
        for pairs in (
            [(1, 3), (2, 1), (3, 2), (4, 4), (5, 5)],
            [(1, 1), (2, 4), (3, 2), (4, 3), (5, 5), (6, 8), (7, 7)],
        ):
            segs = build_segments(pairs, L1, L2)
            for prev, nxt in zip(segs, segs[1:]):
                self.assertLessEqual(prev["l1_hi"], nxt["l1_lo"])
                self.assertLess(prev["l2_hi"], nxt["l2_lo"])


class FlaskFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.app = create_app(self.db_path)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()
    def _import(self, l1=None, l2=None):
        l1 = l1 or "\n".join(L1)
        l2 = l2 or "\n".join(L2)
        return self.client.post("/import", data={"l1_text": l1, "l2_text": l2},
                                follow_redirects=True)

    def _pairs(self, text, expect_status=200):
        # 统一跟随 PRG 重定向，以便直接断言最终页面上的 flash 提示
        resp = self.client.post("/pairs", data={"pairs_text": text},
                                follow_redirects=True)
        self.assertEqual(resp.status_code, expect_status)
        return resp

    def _segments(self):
        import sqlite3
        from app import storage
        conn = storage.get_db(self.db_path)
        try:
            rows = storage.list_segments(conn)
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def test_empty_home_and_sample_load(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("工作区为空", resp.text)

        resp = self.client.post("/sample", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        segs = self._segments()
        self.assertGreaterEqual(len(segs), 5)
        # 样例中交叉对应 (8,9)(9,8) 必须合并为同一段
        merged = next(s for s in segs if s["l1_lo"] <= 8 <= s["l1_hi"]
                      and s["l1_lo"] <= 9 <= s["l1_hi"])
        self.assertTrue(merged["l2_lo"] <= 8 and 9 <= merged["l2_hi"])

    def test_full_confirm_and_csv_export(self):
        self._import()
        self._pairs("1,1\n2,2\n3,3\n")
        segs = self._segments()
        self.assertEqual(len(segs), 3)

        for seg in segs:
            resp = self.client.post(
                f"/segments/{seg['id']}/confirm",
                data={"fingerprint": seg["fingerprint"]},
                follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)

        resp = self.client.get("/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data.startswith(b"\xef\xbb\xbf"))
        text = resp.data.decode("utf-8-sig")
        self.assertIn("段号,左侧行号范围,右侧行号范围", text)
        self.assertEqual(text.count("\n"), 4)  # 表头 + 3 条
        self.assertIn("左1", text)

    def test_invalid_pairs_rejected_entirely_keeps_old(self):
        self._import()
        self._pairs("1,1\n2,2\n")
        before = self._segments()
        self.assertEqual(len(before), 2)

        # 行号不存在 + 无法解析：整批退回（PRG 重定向后页面 200，flash 提示原因）
        resp = self._pairs("99,1\n只写了一个,2\n", expect_status=200)
        self.assertIn("整批退回", resp.text)
        after = self._segments()
        self.assertEqual([s["id"] for s in after], [s["id"] for s in before])

        # 旧确认清单仍可下载
        self.client.post(f"/segments/{before[0]['id']}/confirm",
                         data={"fingerprint": before[0]["fingerprint"]})
        csv_resp = self.client.get("/export.csv")
        self.assertIn("左1", csv_resp.data.decode("utf-8-sig"))

    def test_stale_page_confirmation_rejected_but_unchanged_segment_ok(self):
        self._import()
        # 4 个独立段，修订只涉及前两段相关行，最后一段 (4,4) 的内容在修订后原样保留
        self._pairs("1,1\n2,2\n3,3\n4,4\n")
        old = self._segments()
        stale_fp_seg2 = old[1]["fingerprint"]
        unchanged_fp = old[3]["fingerprint"]   # 第 4 段 (4,4) 内容不会变
        stale_id_seg2 = old[1]["id"]
        stale_id_seg4 = old[3]["id"]

        # 修订对应关系：前两段相关行被改写，全部段回到待确认
        self._pairs("1,1\n2,2\n2,3\n3,3\n4,4\n")
        new = self._segments()
        self.assertTrue(all(not s["confirmed"] for s in new))

        # 旧页面确认「变过的段」：旧 id 行的指纹已变，且旧指纹在新表中不存在 -> 拒绝
        resp = self.client.post(f"/segments/{stale_id_seg2}/confirm",
                                data={"fingerprint": stale_fp_seg2},
                                follow_redirects=True)
        self.assertIn("已经变化", resp.text)
        self.assertTrue(all(not s["confirmed"] for s in self._segments()))

        # 一直未变的段：即使旧页面里的段 id 已被重建、段号改变，
        # 只要指纹仍能在新表中匹配到，就允许用旧页面确认
        resp = self.client.post(f"/segments/{stale_id_seg4}/confirm",
                                data={"fingerprint": unchanged_fp},
                                follow_redirects=True)
        self.assertIn("已确认", resp.text)
        target = next(s for s in self._segments() if s["fingerprint"] == unchanged_fp)
        self.assertEqual(target["confirmed"], 1)

        # 改回原样后：指纹值虽与最初相同，但确认状态已被清空，仍须重审
        self._pairs("1,1\n2,2\n3,3\n4,4\n")
        self.assertTrue(all(not s["confirmed"] for s in self._segments()))

    def test_change_back_still_requires_review(self):
        self._import()
        self._pairs("1,1\n2,2\n")
        first = self._segments()
        self.client.post(f"/segments/{first[0]['id']}/confirm",
                         data={"fingerprint": first[0]["fingerprint"]})
        # 改一次
        self._pairs("1,1\n2,2\n3,3\n")
        # 再改回原样
        self._pairs("1,1\n2,2\n")
        again = self._segments()
        self.assertTrue(all(not s["confirmed"] for s in again))

    def test_reimport_subtitles_resets_confirmation(self):
        self._import()
        self._pairs("1,1\n2,2\n")
        seg = self._segments()[0]
        self.client.post(f"/segments/{seg['id']}/confirm",
                         data={"fingerprint": seg["fingerprint"]})

        # 重新导入字幕（行号仍有效），确认状态清空、段按新文本重建
        new_l1 = "\n".join(["左1-改"] + L1[1:])
        self._import(l1=new_l1)
        segs = self._segments()
        self.assertTrue(all(not s["confirmed"] for s in segs))
        self.assertIn("左1-改", segs[0]["l1_text"])

        # 新字幕导致旧对应越界 -> 整批退回，旧数据保留
        short_l1 = "\n".join(L1[:1])
        resp = self._import(l1=short_l1)
        self.assertIn("新字幕未保存", resp.text)
        kept = self._segments()
        self.assertEqual(len(kept), 2)

    def test_missing_subtitle_rejected(self):
        resp = self.client.post("/import", data={"l1_text": "", "l2_text": "x"},
                                follow_redirects=True)
        self.assertIn("至少需要一行", resp.text)

    def test_pairs_without_subtitles_rejected(self):
        resp = self.client.post("/pairs", data={"pairs_text": "1,1"},
                                follow_redirects=True)
        self.assertIn("请先粘贴", resp.text)

    def test_reset_clears_workspace(self):
        self._import()
        self._pairs("1,1\n")
        self.client.post("/reset", follow_redirects=True)
        resp = self.client.get("/")
        self.assertIn("工作区为空", resp.text)
        self.assertEqual(self.client.get("/export.csv").data.decode("utf-8-sig").count("\n"), 1)


class ConcurrencyAndAtomicityTests(unittest.TestCase):
    """交错保存、事务回滚、重启恢复。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.app = create_app(self.db_path)
        self.app.config["TESTING"] = True
        # 同一应用的两个客户端 = 两个浏览器窗口
        self.win_a = self.app.test_client()
        self.win_b = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _import(self, client, l1, l2):
        return client.post(
            "/import", data={"l1_text": "\n".join(l1), "l2_text": "\n".join(l2)},
            follow_redirects=True,
        )

    def _pairs(self, client, text):
        return client.post(
            "/pairs", data={"pairs_text": text}, follow_redirects=True
        )

    def _workspace(self):
        conn = storage.get_db(self.db_path)
        try:
            with storage.read_snapshot(conn):
                snap = storage.load_snapshot(conn)
                segs = [dict(r) for r in storage.list_segments(conn)]
            return snap, segs
        finally:
            conn.close()

    def _inject_after_snapshot(self, action):
        """在保存流程「读取快照之后、提交之前」插入另一窗口的一次完整保存。"""
        original = storage.load_snapshot
        state = {"done": False}

        def wrapper(conn):
            snap = original(conn)
            if not state["done"]:
                state["done"] = True
                action()
            return snap

        return mock.patch.object(storage, "load_snapshot", side_effect=wrapper)

    def test_interleaved_subtitle_and_pairs_save_stays_consistent(self):
        """窗口 A 缩短字幕的同时窗口 B 换对应表：A 不能把引用旧行号的
        对应/分段与缩短后的字幕一起保存。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n3,3\n")

        def window_b_saves_pairs():
            # B 在 A 读取快照后提交一份引用第 3 行的新对应表
            other = self.app.test_client()
            other.post("/pairs", data={"pairs_text": "1,1\n2,2\n3,3\n"},
                       follow_redirects=False)

        short_l1 = L1[:2]  # 只剩 2 行，与 B 写入的 (3,3) 冲突
        with self._inject_after_snapshot(window_b_saves_pairs):
            resp = self._import(self.win_a, short_l1, L2)

        # A 重读最新状态后重新校验：新字幕与现行对应表冲突，整批退回
        self.assertIn("新字幕未保存", resp.text)
        snap, segs = self._workspace()
        self.assertEqual(snap.n1, len(L1))       # 旧字幕仍在
        self.assertEqual(len(snap.pairs), 3)      # B 的对应表已生效
        self.assertTrue(segs)
        valid = set(snap.pairs)
        for seg in segs:
            self.assertLessEqual(seg["l1_hi"], snap.n1)
            self.assertLessEqual(seg["l2_hi"], snap.n2)
            for pair in json.loads(seg["pairs_json"]):
                self.assertIn(tuple(pair), valid)
            expected_l1 = "\n".join(L1[seg["l1_lo"] - 1:seg["l1_hi"]])
            self.assertEqual(seg["l1_text"], expected_l1)

    def test_pairs_save_recomputes_against_latest_subtitles(self):
        """B 在 A 换对应表的过程中保存了新字幕：A 冲突后必须按新字幕重算并提交。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n")

        new_l1 = [f"新左{i}" for i in range(1, 13)]  # 变长，旧对应仍有效

        def window_b_saves_subtitles():
            self._import(self.win_b, new_l1, L2)

        with self._inject_after_snapshot(window_b_saves_subtitles):
            resp = self._pairs(self.win_a, "1,1\n2,2\n3,3\n")

        self.assertIn("对应关系已整表替换", resp.text)
        snap, segs = self._workspace()
        self.assertEqual(snap.n1, 12)
        self.assertIn("新左3", segs[2]["l1_text"])
        self.assertNotIn("左3", segs[2]["l1_text"].replace("新左3", ""))
        # 本次提交基于最新修订号，分段与字幕同一版本
        self.assertTrue(all(s["revision"] == snap.revision for s in segs))

    def test_failure_before_commit_keeps_old_workspace(self):
        """分段写入阶段失败：字幕 / 对应 / 段 / 确认清单整体回滚。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n")
        _, pending_segs = self._workspace()
        self.win_a.post(
            f"/segments/{pending_segs[0]['id']}/confirm",
            data={"fingerprint": pending_segs[0]["fingerprint"]},
        )
        before_snap, before_segs = self._workspace()
        self.assertEqual(before_segs[0]["confirmed"], 1)
        before_csv = self.win_a.get("/export.csv").data

        with mock.patch.object(
            storage, "_insert_segments", side_effect=RuntimeError("模拟写入中断")
        ):
            resp = self._pairs(self.win_a, "1,1\n2,2\n3,3\n")
        self.assertIn("保存失败", resp.text)
        self.assertIn("均已保留", resp.text)

        after_snap, after_segs = self._workspace()
        self.assertEqual(after_snap, before_snap)
        self.assertEqual(
            [(s["id"], s["fingerprint"], s["confirmed"]) for s in after_segs],
            [(s["id"], s["fingerprint"], s["confirmed"]) for s in before_segs],
        )
        self.assertEqual(self.win_a.get("/export.csv").data, before_csv)

    def test_restart_reopens_same_data(self):
        """进程重启（重新 create_app）后，已提交的字幕、对应、分段与确认仍在。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n")
        _, segs = self._workspace()
        self.win_a.post(
            f"/segments/{segs[0]['id']}/confirm",
            data={"fingerprint": segs[0]["fingerprint"]},
        )
        csv_before = self.win_a.get("/export.csv").data

        app2 = create_app(self.db_path)
        client2 = app2.test_client()
        page = client2.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("已确认 1 / 2 段", page.text)
        self.assertEqual(client2.get("/export.csv").data, csv_before)

    def test_repeated_conflicts_give_up_without_writing(self):
        """持续冲突超过重试上限：明确提示重试，且不写入半套数据。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n")
        before_snap, before_segs = self._workspace()
        counter = {"n": 0}

        def always_conflict(conn, expected_revision, plan):
            counter["n"] += 1
            return False

        with mock.patch.object(storage, "apply_workspace", side_effect=always_conflict):
            resp = self._pairs(self.win_a, "1,1\n2,2\n3,3\n")
        self.assertIn("并发修改频繁，请稍后重试", resp.text)
        self.assertIn("均未改变", resp.text)
        self.assertEqual(counter["n"], 5)  # MAX_SAVE_ATTEMPTS
        after_snap, after_segs = self._workspace()
        self.assertEqual(after_snap, before_snap)
        self.assertEqual(
            [(s["id"], s["fingerprint"]) for s in after_segs],
            [(s["id"], s["fingerprint"]) for s in before_segs],
        )

    def test_both_interleaved_saves_commit_and_leave_one_version(self):
        """A、B 交错提交字幕与对应表：两个提交都成功，最终版本自洽。"""
        self._import(self.win_a, L1, L2)

        def window_b_saves():
            self._pairs(self.win_b, "1,1\n2,2\n3,3\n")

        with self._inject_after_snapshot(window_b_saves):
            resp = self._import(self.win_a, L1[:5], L2[:5])
        # A 重算后发现 B 的对应表引用了第 3 行，与 5 行字幕兼容 -> 一并保存
        self.assertIn("字幕已更新", resp.text)
        snap, segs = self._workspace()
        self.assertEqual(snap.n1, 5)
        self.assertEqual(len(snap.pairs), 3)
        self.assertTrue(all(s["revision"] == snap.revision for s in segs))
        for seg in segs:
            for pair in json.loads(seg["pairs_json"]):
                self.assertIn(tuple(pair), set(snap.pairs))
                self.assertLessEqual(pair[0], snap.n1)
                self.assertLessEqual(pair[1], snap.n2)

    def test_browse_and_confirm_while_segments_are_being_computed(self):
        """切段计算期间（尚未持写锁）：另一窗口仍能浏览、确认当前片段并下载 CSV。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n")
        _, segs = self._workspace()
        # 编校员先确认第 1 段
        self.win_a.post(
            f"/segments/{segs[0]['id']}/confirm",
            data={"fingerprint": segs[0]["fingerprint"]},
        )

        import app as app_package

        original_build = app_package.build_segments
        observations = {}

        def slow_build(*args, **kwargs):
            # 模拟耗时的切段计算：期间另一个窗口浏览、确认、下载
            other = self.app.test_client()
            page = other.get("/")
            observations["page_status"] = page.status_code
            observations["page_segments"] = "已确认 1 / 2 段" in page.text
            csv = other.get("/export.csv")
            observations["csv_status"] = csv.status_code
            observations["csv_has_row"] = "左1" in csv.data.decode("utf-8-sig")
            # 确认第 2 段（此时保存尚未开始写事务，应成功）
            target = next(s for s in segs if s["seg_no"] == 2)
            resp = other.post(
                f"/segments/{target['id']}/confirm",
                data={"fingerprint": target["fingerprint"]},
                follow_redirects=True,
            )
            observations["confirm_status"] = resp.status_code
            observations["confirmed_2"] = "第 2 段已确认" in resp.text
            return original_build(*args, **kwargs)

        with mock.patch.object(app_package, "build_segments", side_effect=slow_build):
            resp = self._pairs(self.win_a, "1,1\n2,2\n3,3\n")

        self.assertEqual(observations["page_status"], 200)
        self.assertTrue(observations["page_segments"])       # 浏览到当前片段及确认状态
        self.assertEqual(observations["csv_status"], 200)
        self.assertTrue(observations["csv_has_row"])          # 能下载确认 CSV
        self.assertEqual(observations["confirm_status"], 200)
        self.assertTrue(observations["confirmed_2"])          # 能确认当前片段
        # 新版本生效后按既有语义回到待确认
        self.assertIn("对应关系已整表替换", resp.text)
        _, after = self._workspace()
        self.assertTrue(all(not s["confirmed"] for s in after))

    def test_page_read_uses_single_snapshot(self):
        """页面渲染期间另一窗口提交新版本：本次读取必须仍是完整旧版本。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n")

        original = storage.list_segments

        def list_segments_then_other_window_saves(conn):
            rows = original(conn)
            # 模拟渲染到一半时 B 完成一次完整保存（另一个连接、独立事务；
            # follow_redirects=False，避免 B 的页面渲染再次进入本函数）
            other = self.app.test_client()
            other.post(
                "/pairs", data={"pairs_text": "1,1\n2,2\n3,3\n4,4\n"},
                follow_redirects=False,
            )
            return rows

        with mock.patch.object(
            storage, "list_segments", side_effect=list_segments_then_other_window_saves
        ):
            resp = self.win_a.get("/")
        self.assertEqual(resp.status_code, 200)
        # 页面上的分段全部来自旧版本（2 段），不能混入新版本的 4 段或待对齐行
        self.assertIn("已确认 0 / 2 段", resp.text)
        self.assertNotIn("已确认 0 / 4 段", resp.text)

    def test_confirmation_during_failed_save_is_preserved(self):
        """保存中断时确认清单保留：确认请求本身不受影响。"""
        self._import(self.win_a, L1, L2)
        self._pairs(self.win_a, "1,1\n2,2\n")
        _, segs = self._workspace()
        self.win_a.post(
            f"/segments/{segs[0]['id']}/confirm",
            data={"fingerprint": segs[0]["fingerprint"]},
        )

        # 模拟另一保存事务正持有写锁：确认不破坏数据，也不误报成功
        holder = storage.get_db(self.db_path)
        holder.execute("BEGIN IMMEDIATE")
        probe = storage.get_db(self.db_path)
        try:
            outcome, _ = storage.confirm_segment_atomic(
                probe, segs[1]["id"], segs[1]["fingerprint"],
                attempts=2, busy_timeout_ms=10,
            )
        finally:
            probe.close()
            holder.execute("ROLLBACK")
            holder.close()
        self.assertEqual(outcome, "busy")
        _, after = self._workspace()
        self.assertEqual(sum(s["confirmed"] for s in after), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
