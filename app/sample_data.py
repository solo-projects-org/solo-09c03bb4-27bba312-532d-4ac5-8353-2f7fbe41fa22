# -*- coding: utf-8 -*-
"""内置样例：同一段节目的中文 / 英文定稿字幕，拆句方式不同。

样例刻意覆盖：
- 一对一对应
- 一对多 / 多对一（一行对多行）
- 交叉对应（8↔9, 9↔8）导致两个连通分量顺序反转，被迫合并为较粗的一段
- 待对齐行：左侧第 2、5 行在所有段之外；右侧第 5 行在所有段之外
  （右侧第 11 行虽未参与对应，但落在段 7 的 10–12 行覆盖范围内，按规则并入该段文本）
"""

SAMPLE_L1 = """大家好，欢迎收听本期城市夜谈。
（片头音乐）
今天我们聊聊老街的故事。
这条街有上百年历史，藏着几代人的回忆。
【旁白】
老茶馆早上五点就开门。
熟客们总坐同一个位置，点同一壶茶。
后来街道改造，老店铺陆续搬走。
如今只剩下那块旧招牌，还挂在原地。
感谢收听，我们下期再见。"""

SAMPLE_L2 = """Hi everyone, welcome to City Night Talk.
Tonight, stories of the old street.
This street is over a hundred years old.
It holds the memories of several generations.
(MUSIC STING)
The old teahouse opens at five in the morning.
The regulars keep the same seats and order the same tea.
Later came the urban renewal.
One by one, the old shops moved away.
Today only the old signboard remains, still hanging in place.
[END THEME]
Thanks for listening. See you next time."""

SAMPLE_PAIRS = """# 每行一对行号：左侧行号  右侧行号（支持逗号、制表符、冒号、箭头、空格分隔）
1, 1
3, 2
4, 3
4, 4
6, 6
7, 7
8, 9
9, 8
10, 10
10, 12"""


def sample_payload() -> dict:
    return {"l1_text": SAMPLE_L1, "l2_text": SAMPLE_L2, "pairs_text": SAMPLE_PAIRS}
