"""跨版本续播纯领域运算测试（不经过 HTTP，也不逐采样展开）。"""

from __future__ import annotations

import time

import pytest

from app.playback import (
    Correspondence,
    earliest_unlistened,
    effective_listened,
    listened_length,
    map_ranges,
    map_through_revisions,
    pending_relisten,
    validate_correspondence,
)


def test_validate_correspondence_rules():
    groups = validate_correspondence(
        [
            Correspondence(0, 50, 50, 100),
            Correspondence(50, 100, 0, 50),
        ],
        old_total=100,
        new_total=120,
    )
    assert len(groups) == 2

    with pytest.raises(ValueError):
        validate_correspondence(
            [Correspondence(0, 50, 0, 30)], 100, 120
        )
    with pytest.raises(ValueError):
        validate_correspondence(
            [Correspondence(0, 60, 0, 60), Correspondence(50, 100, 70, 120)],
            100,
            120,
        )
    with pytest.raises(ValueError):
        validate_correspondence(
            [Correspondence(0, 100, 0, 100)], 100, 90
        )
    with pytest.raises(ValueError):
        validate_correspondence(
            [Correspondence(0, 100, 0, 100)], 90, 100
        )


def test_map_ranges_drops_unmapped_and_handles_overlap():
    groups = [Correspondence(0, 40, 10, 50)]
    assert map_ranges([(0, 100)], groups) == [(10, 50)]
    # 区间跨越对应组边界：只保留落在组内的部分
    assert map_ranges([(30, 60)], groups) == [(40, 50)]
    # 完全不在对应组内：掉失
    assert map_ranges([(40, 60)], groups) == []


def test_map_through_revisions_loses_at_any_level():
    level1 = [Correspondence(0, 100, 0, 100)]
    level2 = [Correspondence(0, 40, 10, 50)]
    assert map_through_revisions([level1, level2], [(0, 100)]) == [(10, 50)]
    # 没有对应关系的输入直接掉失
    assert map_through_revisions([level1], []) == []


def test_effective_listened_union_and_threshold():
    # 两个会话各听一半，取并集
    listened = effective_listened(
        [(1, [(0, 30)]), (2, [(30, 60)])], [], 60
    )
    assert listened == [(0, 60)]
    assert earliest_unlistened(listened, 60) is None

    # 标记之后的会话才能重新盖过标记
    only_early = effective_listened([(1, [(0, 60)])], [(2, [(0, 20)])], 60)
    assert only_early == [(20, 60)]
    late = effective_listened(
        [(1, [(0, 60)]), (3, [(0, 20)])], [(2, [(0, 20)])], 60
    )
    assert late == [(0, 60)]


def test_effective_listened_max_threshold_wins():
    # 两个标记重叠，后一个序号更大，需要更新的会话才能消掉
    listened = effective_listened(
        [(1, [(0, 30)]), (2, [(0, 10)])],
        [(1, [(0, 10)]), (3, [(10, 30)])],
        30,
    )
    # [0,10) 被序号 1 标记，会话 1 能消掉；[10,30) 被序号 3 标记，没有更晚会话
    assert listened == [(0, 10)]


def test_pending_relisten_and_length():
    listened = [(0, 10), (20, 30)]
    marks = [(1, [(0, 10)]), (2, [(10, 30)])]
    # 标记覆盖 [0,30)，已听只覆盖 [0,10) 与 [20,30)，中间仍待重听
    assert pending_relisten(marks, listened) == [(10, 20)]
    assert pending_relisten(marks, []) == [(0, 30)]
    assert pending_relisten(marks, [(0, 30)]) == []
    assert listened_length([(0, 10), (20, 30)]) == 20


def test_hundreds_of_millions_not_expanded():
    # 单区间 3 亿采样，映射与判定都是常数级
    groups = [Correspondence(0, 300_000_000, 1000, 300_001_000)]
    t = time.time()
    for _ in range(500):
        assert map_ranges([(0, 300_000_000)], groups) == [(1000, 300_001_000)]
    assert time.time() - t < 1.0

    # 大量标记 + 报告仍只按端点扫描
    marks = [(i, [(i * 100, i * 100 + 50)]) for i in range(1, 2000)]
    reports = [(0, [(0, 200_000)]), (5000, [(0, 200_000)])]
    listened = effective_listened(reports, marks, 200_000)
    assert listened == [(0, 200_000)]
