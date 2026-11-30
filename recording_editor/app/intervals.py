"""纯区间运算工具。

系统中所有“长度”都以采样数计量，区间一律为半开区间 [start, end)。
数亿采样也只表现为几个整数区间，绝不逐采样展开。
"""

from __future__ import annotations

from typing import List, Sequence, Tuple


def validate_half_open(start: int, end: int) -> None:
    """校验半开区间合法性：端点非负且长度为正。"""
    if not isinstance(start, int) or not isinstance(end, int):
        raise ValueError("采样坐标必须为整数")
    if start < 0 or end <= start:
        raise ValueError(f"非法半开区间 [{start}, {end})：要求 0 <= start < end")


def merge_intervals(intervals: Sequence[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """把若干 [start, end) 区间合并为互不重叠、按起点排序的并集。

    相邻（前一个 end == 后一个 start）的区间也合并，
    因为复核目标要表达“连续的一段”。
    """
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged: List[Tuple[int, int]] = []
    for s, e in ordered:
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


def subtract_intervals(
    span: Tuple[int, int], holes: Sequence[Tuple[int, int]]
) -> List[Tuple[int, int]]:
    """从单个区间 span 中挖掉 holes（均为同一坐标空间的半开区间）。"""
    s, e = span
    if e <= s:
        return []
    remaining: List[Tuple[int, int]] = []
    cursor = s
    for hs, he in merge_intervals(holes):
        if he <= cursor:
            continue
        if hs >= e:
            break
        if hs > cursor:
            remaining.append((cursor, min(hs, e)))
        cursor = max(cursor, he)
        if cursor >= e:
            break
    if cursor < e:
        remaining.append((cursor, e))
    return remaining


def covers_full_range(
    windows: Sequence[Tuple[int, int]], total_length: int
) -> List[Tuple[int, int]]:
    """合并稿件坐标上的覆盖窗口，返回未被覆盖的缺口列表。

    返回空列表表示 [0, total_length) 被完整覆盖。
    """
    merged = merge_intervals(windows)
    missing: List[Tuple[int, int]] = []
    cursor = 0
    for s, e in merged:
        if s > cursor:
            missing.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < total_length:
        missing.append((cursor, total_length))
    return missing
