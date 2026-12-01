"""跨版本续播的纯领域运算。

全部逻辑只处理半开采样区间，不逐采样展开：数亿采样的节目与几十采样的
节目计算量同阶。

核心概念
=========

* **节目版号（program revision）**：一个节目每次切版生成的新版号，绑定
  某次正式发布。播放坐标就是该发布快照的稿件坐标 ``[0, total_samples)``。
* **片段对应关系（correspondence）**：一次切版给出的若干组对应，每组由
  旧版、新版各一个 *等长* 半开区间组成，组内从头到尾逐位对应（平移映射）。
  同一版内各组不得重叠；组的排列顺序不影响语义（允许调换）。
* **继承**：旧版区间只有落在对应组内才映射到新版；没被任何组覆盖的新版
  内容视为没听过。
* **待重听**：标记区间的“已听”立即清除；只有标记之后开启的会话补报
  才能重新把它听完。标记与上报都按历次切版逐级映射到当前版。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .intervals import merge_intervals, subtract_intervals, validate_half_open

Interval = Tuple[int, int]


@dataclass(frozen=True)
class Correspondence:
    """一组跨版本对应：旧版 [source_start, source_end) -> 新版 [target_start, ...)。

    两组区间长度必须相等，组内逐位对应。
    """

    source_start: int
    source_end: int
    target_start: int
    target_end: int

    @property
    def length(self) -> int:
        return self.source_end - self.source_start

    @property
    def shift(self) -> int:
        return self.target_start - self.source_start

    def to_json(self) -> Dict[str, int]:
        return {
            "source_start": self.source_start,
            "source_end": self.source_end,
            "target_start": self.target_start,
            "target_end": self.target_end,
        }

    @classmethod
    def from_json(cls, item: Dict[str, int]) -> "Correspondence":
        return cls(
            int(item["source_start"]),
            int(item["source_end"]),
            int(item["target_start"]),
            int(item["target_end"]),
        )


def _check_non_overlapping(intervals: Sequence[Interval], side: str) -> None:
    """同一版内各组区间不得重叠（半开区间相邻端点不算重叠）。"""
    ordered = sorted(intervals)
    for (s1, e1), (s2, _e2) in zip(ordered, ordered[1:]):
        if s2 < e1:
            raise ValueError(
                f"{side}侧的对应区间 [{s1}, {e1}) 与 [{s2}, {_e2}) 重叠；"
                "同一版内各组不得重叠"
            )


def validate_correspondence(
    groups: Sequence[Correspondence], old_total: int, new_total: int
) -> List[Correspondence]:
    """校验一次切版的片段对应关系。

    * 每组两段区间等长；
    * 旧版区间落在旧版总长内，新版区间落在新版总长内；
    * 同一版内各组不重叠。
    """
    result: List[Correspondence] = []
    old_spans: List[Interval] = []
    new_spans: List[Interval] = []
    for group in groups:
        try:
            validate_half_open(group.source_start, group.source_end)
            validate_half_open(group.target_start, group.target_end)
        except ValueError as exc:
            raise ValueError(f"对应组区间非法：{exc}") from exc
        if group.source_end - group.source_start != group.target_end - group.target_start:
            raise ValueError(
                f"对应组两段区间必须等长：旧版 "
                f"[{group.source_start}, {group.source_end}) 长 "
                f"{group.source_end - group.source_start}，新版 "
                f"[{group.target_start}, {group.target_end}) 长 "
                f"{group.target_end - group.target_start}"
            )
        if group.source_end > old_total:
            raise ValueError(
                f"对应组旧版区间 [{group.source_start}, {group.source_end}) "
                f"超出旧版总长 {old_total}"
            )
        if group.target_end > new_total:
            raise ValueError(
                f"对应组新版区间 [{group.target_start}, {group.target_end}) "
                f"超出新版总长 {new_total}"
            )
        old_spans.append((group.source_start, group.source_end))
        new_spans.append((group.target_start, group.target_end))
        result.append(group)

    _check_non_overlapping(old_spans, "旧版")
    _check_non_overlapping(new_spans, "新版")
    return result


def map_ranges(
    ranges: Sequence[Interval], groups: Sequence[Correspondence]
) -> List[Interval]:
    """把一层对应关系作用到一组区间上。

    只保留落在对应组内的部分；没对应的部分自然掉失（视为没听过）。
    传入区间可与对应组相交，多余部分被裁掉。
    """
    mapped: List[Interval] = []
    for start, end in merge_intervals(ranges):
        for group in groups:
            lo = max(start, group.source_start)
            hi = min(end, group.source_end)
            if hi > lo:
                mapped.append((lo + group.shift, hi + group.shift))
    return merge_intervals(mapped)


def map_through_revisions(
    chains: Sequence[Sequence[Correspondence]], ranges: Sequence[Interval]
) -> List[Interval]:
    """沿历次切版逐级映射：任一层没有对应的内容都不会出现在结果里。"""
    current = merge_intervals(ranges)
    for groups in chains:
        if not current:
            break
        current = map_ranges(current, groups)
    return current


# 某会话（或某次标记）映射到当前版后的记录：(序号, 区间列表)
SeqIntervals = Tuple[int, List[Interval]]


def _segment_max_seq(
    items: Sequence[SeqIntervals], total: int, points: List[int]
) -> List[Optional[int]]:
    """扫描线求每个相邻端点小段上覆盖它的记录最大序号。

    以“起点入堆、终点懒删除”维护当前覆盖区间的序号大顶堆，复杂度
    O(n log n)，与采样总数无关。返回与 ``zip(points, points[1:])`` 对齐的
    最大序号列表（该段无任何记录覆盖时为 None）。
    """
    import heapq

    boundaries = list(points)
    uid_to_seq: Dict[int, int] = {}
    start_events: Dict[int, List[int]] = {}
    end_events: Dict[int, List[int]] = {}
    uid = 0
    for seq, intervals in items:
        for s, e in intervals:
            lo = max(0, min(total, s))
            hi = max(0, min(total, e))
            if hi <= lo:
                continue
            uid_to_seq[uid] = seq
            start_events.setdefault(lo, []).append(uid)
            end_events.setdefault(hi, []).append(uid)
            uid += 1

    heap: List[Tuple[int, int]] = []  # (-seq, uid)
    result: List[Optional[int]] = []
    for a, b in zip(boundaries, boundaries[1:]):
        if b <= a:
            continue
        for item_uid in end_events.get(a, []):
            # uid 出表即视为不活跃；堆顶按需懒删除
            uid_to_seq.pop(item_uid, None)
        for item_uid in start_events.get(a, []):
            heapq.heappush(heap, (-uid_to_seq[item_uid], item_uid))
        while heap and heap[0][1] not in uid_to_seq:
            heapq.heappop(heap)
        result.append(-heap[0][0] if heap else None)
    return result


def effective_listened(
    reports: Sequence[SeqIntervals],
    marks: Sequence[SeqIntervals],
    total_samples: int,
) -> List[Interval]:
    """在当前版上计算“确实算已听”的区间。

    规则：
    * 所有会话的已听范围取并集；
    * 每个待重听标记点把覆盖它的采样清成未听，直到出现一个 *标记之后开启*
      的会话（``session_seq >= mark_seq``）补报了该采样；
    * 多个标记重叠时，以覆盖该采样的最大标记序号为准。

    逐段判定只依赖所有区间端点，用扫描线维护每段的“最大标记序号”和
    “最大会话序号”。某段算已听当且仅当有报告覆盖它，且报告的会话序号
    不小于覆盖它的最大标记序号（无标记时视为已听）。不逐采样展开。
    """
    if total_samples <= 0:
        return []

    points = {0, total_samples}
    for _seq, intervals in reports:
        for s, e in intervals:
            points.add(max(0, min(total_samples, s)))
            points.add(max(0, min(total_samples, e)))
    for _seq, intervals in marks:
        for s, e in intervals:
            points.add(max(0, min(total_samples, s)))
            points.add(max(0, min(total_samples, e)))
    boundaries = sorted(points)

    report_max = _segment_max_seq(reports, total_samples, boundaries)
    mark_max = _segment_max_seq(marks, total_samples, boundaries)

    listened: List[Interval] = []
    for start, end, rs, ms in zip(
        boundaries, boundaries[1:], report_max, mark_max
    ):
        if end <= start or rs is None:
            continue
        if ms is not None and rs < ms:
            continue
        listened.append((start, end))
    return merge_intervals(listened)


def earliest_unlistened(
    listened: Sequence[Interval], total_samples: int
) -> Optional[int]:
    """最早未听的位置；全部听完返回 None。"""
    cursor = 0
    for start, end in merge_intervals(listened):
        if start > cursor:
            return cursor
        cursor = max(cursor, end)
    if cursor < total_samples:
        return cursor
    return None


def pending_relisten(
    marks: Sequence[SeqIntervals], listened: Sequence[Interval]
) -> List[Interval]:
    """仍未补报完成的待重听区间（标记区间并集减去已听区间）。"""
    marked = merge_intervals(
        [(s, e) for _seq, intervals in marks for s, e in intervals]
    )
    pending: List[Interval] = []
    for start, end in marked:
        pending.extend(subtract_intervals((start, end), listened))
    return merge_intervals(pending)


def listened_length(intervals: Sequence[Interval]) -> int:
    return sum(e - s for s, e in intervals)
