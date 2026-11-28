# -*- coding: utf-8 -*-
"""核心对齐算法：按对应关系把两侧字幕切为尽可能细的有序双语段。

规则（对应需求）：
- 一行可对应多行；每条对应两端必须在同一段。
- 各段在左右两侧互不重叠、顺序一致；段边界尽量细。
- 段在两侧都覆盖「段内对应涉及的首行 ~ 末行」之间的全部行
  （中间未参与对应的行也并入段文本）。
- 段覆盖范围之外的行属于「待对齐」行。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import List, Sequence, Tuple

Pair = Tuple[int, int]

# 一行一对行号，支持逗号 / 制表符 / 冒号 / 箭头 / 空白等分隔，也兼容 "3-7" 这类写法。
_NUMBER_RE = re.compile(r"\d+")


def parse_pairs(raw: str) -> Tuple[List[Pair], List[str]]:
    """解析对应关系文本。

    返回 (去重后的行号对, 错误信息列表)。空行与以 # 开头的注释行会被跳过。
    本函数只做格式与基本取值校验，行号是否越界由调用方结合两侧行数判断。
    """
    pairs: List[Pair] = []
    seen = set()
    errors: List[str] = []
    for lineno, raw_line in enumerate(raw.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        nums = _NUMBER_RE.findall(line)
        if len(nums) != 2:
            errors.append(f"第 {lineno} 行无法解析为两个行号：{raw_line!r}")
            continue
        a, b = int(nums[0]), int(nums[1])
        if a < 1 or b < 1:
            errors.append(f"第 {lineno} 行行号必须为正整数：{raw_line!r}")
            continue
        pair = (a, b)
        if pair in seen:
            continue
        seen.add(pair)
        pairs.append(pair)
    return pairs, errors


def validate_pairs(pairs: Sequence[Pair], n1: int, n2: int) -> List[str]:
    """校验行号对是否都指向真实存在的行，返回错误信息列表（空列表表示通过）。"""
    errors: List[str] = []
    for a, b in pairs:
        if a > n1:
            errors.append(f"左侧行号 {a} 不存在（左侧共 {n1} 行）")
        if b > n2:
            errors.append(f"右侧行号 {b} 不存在（右侧共 {n2} 行）")
    return errors


def build_segments(
    pairs: Sequence[Pair], lines1: Sequence[str], lines2: Sequence[str]
) -> List[dict]:
    """根据对应关系构建尽可能细的有序双语段。

    步骤：
    1. 以并查集把共享行号的对应合并为连通分量（同一分量必须在同一段）；
    2. 分量按两侧行号区间排序；
    3. 贪心扫描，仅当下一分量与当前段两侧区间都不重叠、且右侧顺序不反转时另起新段，
       否则并入当前段。由此得到满足约束的最细分段。
    """
    n1, n2 = len(lines1), len(lines2)
    parent = list(range(n1 + n2))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for a, b in pairs:
        union(a - 1, n1 + (b - 1))

    groups: dict[int, list[Pair]] = {}
    for pair in pairs:
        root = find(pair[0] - 1)
        groups.setdefault(root, []).append(pair)

    components = []
    for group_pairs in groups.values():
        l1_nums = [p[0] for p in group_pairs]
        l2_nums = [p[1] for p in group_pairs]
        components.append(
            {
                "pairs": sorted(group_pairs),
                "l1_lo": min(l1_nums),
                "l1_hi": max(l1_nums),
                "l2_lo": min(l2_nums),
                "l2_hi": max(l2_nums),
            }
        )

    # 以左侧区间为主序、右侧为次序
    components.sort(key=lambda c: (c["l1_lo"], c["l1_hi"], c["l2_lo"], c["l2_hi"]))

    # 贪心扫描 + 栈式回并：
    # 新分量与当前段在任一侧区间重叠、或右侧顺序反转时并入当前段；
    # 并入后右侧区间可能向左扩张到更早的段，因此沿栈继续回并，
    # 保证最终各段在两侧都不重叠且顺序一致。
    merged: List[dict] = []
    for comp in components:
        cur = dict(comp)
        while merged:
            prev = merged[-1]
            overlap_l1 = cur["l1_lo"] <= prev["l1_hi"]
            overlap_l2 = not (
                cur["l2_hi"] < prev["l2_lo"] or cur["l2_lo"] > prev["l2_hi"]
            )
            order_inverted = cur["l2_lo"] < prev["l2_lo"]
            if not (overlap_l1 or overlap_l2 or order_inverted):
                break
            merged.pop()
            cur = {
                "pairs": sorted(prev["pairs"] + cur["pairs"]),
                "l1_lo": min(prev["l1_lo"], cur["l1_lo"]),
                "l1_hi": max(prev["l1_hi"], cur["l1_hi"]),
                "l2_lo": min(prev["l2_lo"], cur["l2_lo"]),
                "l2_hi": max(prev["l2_hi"], cur["l2_hi"]),
            }
        merged.append(cur)

    segments: List[dict] = []
    for index, seg in enumerate(merged, start=1):
        seg_pairs = sorted(seg["pairs"])
        l1_lo, l1_hi = seg["l1_lo"], seg["l1_hi"]
        l2_lo, l2_hi = seg["l2_lo"], seg["l2_hi"]
        segments.append(
            {
                "seg_no": index,
                "l1_lo": l1_lo,
                "l1_hi": l1_hi,
                "l2_lo": l2_lo,
                "l2_hi": l2_hi,
                "pairs": seg_pairs,
                "l1_text": "\n".join(lines1[l1_lo - 1:l1_hi]),
                "l2_text": "\n".join(lines2[l2_lo - 1:l2_hi]),
                "fingerprint": segment_fingerprint(
                    l1_lo, l1_hi, l2_lo, l2_hi, seg_pairs,
                    lines1[l1_lo - 1:l1_hi], lines2[l2_lo - 1:l2_hi],
                ),
            }
        )
    return segments


def segment_fingerprint(
    l1_lo: int,
    l1_hi: int,
    l2_lo: int,
    l2_hi: int,
    pairs: Sequence[Pair],
    l1_texts: Sequence[str],
    l2_texts: Sequence[str],
) -> str:
    """段内容指纹：两侧行号范围、段内对应、两侧行文本任一变化都会改变指纹。"""
    payload = {
        "l1_range": [l1_lo, l1_hi],
        "l2_range": [l2_lo, l2_hi],
        "pairs": sorted((a, b) for a, b in pairs),
        "l1_lines": list(l1_texts),
        "l2_lines": list(l2_texts),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def pending_lines(segments: Sequence[dict], n1: int, n2: int) -> Tuple[List[int], List[int]]:
    """计算两侧未被任何段覆盖的行号（待对齐行）。"""
    covered1 = [False] * (n1 + 1)
    covered2 = [False] * (n2 + 1)
    for seg in segments:
        for i in range(seg["l1_lo"], seg["l1_hi"] + 1):
            covered1[i] = True
        for i in range(seg["l2_lo"], seg["l2_hi"] + 1):
            covered2[i] = True
    return (
        [i for i in range(1, n1 + 1) if not covered1[i]],
        [i for i in range(1, n2 + 1) if not covered2[i]],
    )
