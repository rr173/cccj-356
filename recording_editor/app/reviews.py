"""复核确认的有效性判定。

复核员在 *所听版本* 上确认一个连续稿件范围。该确认在当前稿是否仍然有效，
只取决于当时听到的那些 *录音实例片段* 如今是否仍按原顺序连续完整存活：

* 区段之前的增删只改稿件坐标，不影响有效性；
* 区段内部缺样（实例被叠了墓碑）→ 失效；
* 被插入内容隔开（中间出现别的实例片段）→ 失效；
* 删掉后重新插入同一音源区间是新实例（node_id 不同）→ 旧确认失效；
* 隔开物后来删除、原实例恢复连续 → 自动重新有效。

全程只在区间上运算，与采样总数无关。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .engine import Engine, Piece
from .intervals import merge_intervals

# 有序复核目标：[(node_id, 源起点, 源终点), ...]，按复核时稿件顺序排列。
# 保留顺序而非按节点分组，才能识别“中间夹过别的实例”。
TargetList = List[Tuple[int, int, int]]


@dataclass
class Evaluation:
    valid: bool
    # 有效时：确认内容在当前稿坐标上的覆盖窗口（合并后）
    windows: List[Tuple[int, int]]
    reasons: List[str]


def resolve_review_targets(
    engine: Engine, review_version: int, draft_start: int, draft_end: int
) -> TargetList:
    """把复核时所听版本上的连续范围解析为有序的实例片段目标。"""
    return engine.resolve_range_ordered(draft_start, draft_end, review_version)


def evaluate(engine: Engine, targets: TargetList) -> Evaluation:
    """在当前稿上判定复核目标是否仍按原顺序连续完整存在。"""
    pieces, _gaps, _total = engine.render(engine.current_version)
    reasons: List[str] = []
    windows: List[Tuple[int, int]] = []
    matched_indices: List[int] = []

    # 当前稿按 node_id 建索引：一个节点可能被墓碑/插入切成多个渲染片段
    by_node: Dict[int, List[Tuple[int, Piece]]] = {}
    for idx, piece in enumerate(pieces):
        by_node.setdefault(piece[0], []).append((idx, piece))

    for node_id, src_s, src_e in targets:
        if node_id not in engine.nodes:
            reasons.append(f"实例 {node_id} 已不存在")
            continue
        node_pieces = by_node.get(node_id, [])
        # 用当前存活片段拼回目标源区间：允许目标被后来的插入切成多段，
        # 但只要其中夹有墓碑，存活片段就无法完整拼回 → 缺样失效。
        cursor = src_s
        local_hits: List[Tuple[int, Piece]] = []
        for idx, piece in node_pieces:
            _n, p_src_s, p_src_e, _off = piece
            if p_src_e <= cursor:
                continue
            if p_src_s > cursor:
                break  # 中间出现缺口（墓碑）
            if p_src_s <= cursor < p_src_e:
                local_hits.append((idx, piece))
                if p_src_e >= src_e:
                    cursor = src_e
                    break
                cursor = p_src_e
        if cursor != src_e:
            reasons.append(
                f"实例 {node_id} 的 [{src_s}, {src_e}) 缺样或已被删除"
            )
            continue
        for idx, (_, p_src_s, p_src_e, p_off) in local_hits:
            lo = max(p_src_s, src_s)
            hi = min(p_src_e, src_e)
            win_s = p_off + (lo - p_src_s)
            win_e = p_off + (hi - p_src_s)
            windows.append((win_s, win_e))
            matched_indices.append(idx)

    if reasons:
        return Evaluation(False, [], reasons)

    # 条件一：命中片段在当前渲染序列中必须连续。
    # 下标不连续 = 中间夹着别的实例（被插入内容隔开）；
    # 隔开物被删后，下标重新连续，确认自动恢复。
    if matched_indices != list(range(matched_indices[0], matched_indices[-1] + 1)):
        return Evaluation(False, [], ["原实例之间被后插入的内容隔开，确认不再连续"])

    # 条件二：稿件坐标窗口必须首尾相接且总长不变（防御同节点多片段的边界情况）。
    expected_len = sum(e - s for s, e in windows)
    merged = merge_intervals(windows)
    if len(merged) != 1 or merged[0][1] - merged[0][0] != expected_len:
        return Evaluation(False, [], ["确认范围内存在缺口，无法证明整段已实听"])

    return Evaluation(True, merged, [])


def coverage_windows(
    engine: Engine, stored_reviews: List[Tuple[int, TargetList]]
) -> Tuple[List[Tuple[int, int]], List[int]]:
    """汇总当前稿上所有仍有效确认的覆盖窗口。

    stored_reviews: (review_id, targets) 列表。
    返回 (合并后的覆盖窗口, 有效复核 id 列表)。
    """
    windows: List[Tuple[int, int]] = []
    valid_ids: List[int] = []
    for review_id, targets in stored_reviews:
        result = evaluate(engine, targets)
        if result.valid:
            windows.extend(result.windows)
            valid_ids.append(review_id)
    return merge_intervals(windows), valid_ids
