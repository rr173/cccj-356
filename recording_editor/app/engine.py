"""稿件结构引擎：RGA 风格的稳定锚点树 + 区间墓碑。

设计要点
========

* 每次插入产生一个新的 *实例节点*，节点有全局唯一且永不变更的 node_id；
  “删除后重插同一音源区间”会得到新 node_id，旧复核因此无法覆盖新实例。
* 节点永不物理删除，删除只在实例上叠加 [start, end) 墓碑区间，
  所以历史版本、被删节点内部的缝隙锚点始终可解析。
* 插入位置是稳定的 *缝隙锚点*（anchor）：
    ("head",)                  稿件开头的缝
    ("tail",)                  稿件末尾的缝
    ("at", node_id, offset)    节点 node_id 内、源采样 offset 处的缝
  同一缝内多个插入按服务端受理序号 seq 升序排列，与邻居死活无关。
* 一切长度均为采样数，渲染只产出区间，不逐采样展开；
  数亿采样与几十采样的计算量同阶。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .intervals import merge_intervals, subtract_intervals, validate_half_open

# 锚点：("head",) / ("tail",) / ("at", node_id, offset)
Anchor = Tuple
# 渲染片段：(node_id, 源起点, 源终点, 稿件坐标起点)
Piece = Tuple[int, int, int, int]
# 缝隙标记：(anchor, 稿件坐标)
GapMarker = Tuple[Anchor, int]
# 墓碑：(源起点, 源终点, 写入时稿件版本)
Tomb = Tuple[int, int, int]


@dataclass
class Node:
    node_id: int
    source_id: str
    start: int  # 源采样区间（半开）
    end: int
    anchor: Anchor
    seq: int  # 服务端受理序号，决定同缝内的先后
    version: int  # 受理时的稿件版本


@dataclass
class Engine:
    nodes: Dict[int, Node] = field(default_factory=dict)
    # node_id -> 墓碑列表 (s, e, version)，按 s 排序互不重叠
    tombstones: Dict[int, List[Tomb]] = field(default_factory=dict)
    current_version: int = 0
    _next_id: int = 1
    _next_seq: int = 1

    # ------------------------------------------------------------------ #
    # 渲染
    # ------------------------------------------------------------------ #
    def _alive_pieces_of(self, node_id: int, version: int) -> List[Tuple[int, int]]:
        """节点在 version 版本上仍存活的源采样区间。"""
        node = self.nodes[node_id]
        holes = [(s, e) for (s, e, tv) in self.tombstones.get(node_id, []) if tv <= version]
        return subtract_intervals((node.start, node.end), holes)

    def _child_groups(self, node_id: int) -> List[Tuple[int, List[Node]]]:
        """锚定在 node_id 内部的子节点，按 (缝内偏移, 受理序号) 分组排序。"""
        kids = [
            n
            for n in self.nodes.values()
            if len(n.anchor) == 3 and n.anchor[0] == "at" and n.anchor[1] == node_id
        ]
        kids.sort(key=lambda n: (n.anchor[2], n.seq))
        groups: List[Tuple[int, List[Node]]] = []
        for ch in kids:
            off = ch.anchor[2]
            if groups and groups[-1][0] == off:
                groups[-1][1].append(ch)
            else:
                groups.append((off, [ch]))
        return groups

    def _render_node(
        self, node_id: int, offset: int, version: int
    ) -> Tuple[List[Piece], List[GapMarker], int]:
        """渲染一个节点（递归含其缝内子树）。

        返回 (片段列表, 缝标记列表, 渲染后的稿件坐标)。
        节点即使整体被删，其缝内的插入内容仍在原位置渲染：
        死掉的素材不产片段，但锚定在其中的子树照常输出。
        """
        node = self.nodes[node_id]
        pieces: List[Piece] = []
        gaps: List[GapMarker] = []
        if node.version > version:
            return pieces, gaps, offset

        alive = self._alive_pieces_of(node_id, version)
        groups = self._child_groups(node_id)
        group_offsets = {off for off, _ch in groups}

        # 事件位置只包含：已实体化的锚定缝 + 存活片段边界（墓碑切口）。
        # 任意普通采样间位置不必在此枚举——resolve_gap 用片段坐标反推锚点，
        # 因此数亿采样的节点渲染成本仍只与区间/节点数同阶。
        events = set(group_offsets)
        for a, b in alive:
            events.add(a)
            events.add(b)

        def emit_alive(lo: int, hi: int, cursor: int) -> int:
            """输出节点源坐标 [lo, hi) 中仍存活的部分（可能被墓碑切碎）。"""
            for a, b in alive:
                if b <= lo:
                    continue
                if a >= hi:
                    break
                ps, pe = max(lo, a), min(hi, b)
                if pe > ps:
                    pieces.append((node_id, ps, pe, cursor))
                    cursor += pe - ps
            return cursor

        cursor = offset
        pos = node.start
        for off in sorted(events):
            if off < node.start or off > node.end:
                continue
            # 先输出 [pos, off) 之间本节点的存活素材（死掉的部分自然跳过）
            cursor = emit_alive(pos, off, cursor)
            # 该位置若是锚定缝，发射锚点并渲染缝内子树（按受理顺序）
            if off in group_offsets:
                gaps.append((("at", node_id, off), cursor))
                for children_at_off in (ch for o, ch in groups if o == off):
                    for ch in children_at_off:
                        if ch.version > version:
                            continue
                        p, g, cursor = self._render_node(ch.node_id, cursor, version)
                        pieces.extend(p)
                        gaps.extend(g)
            pos = off
        # 剩余素材
        cursor = emit_alive(pos, node.end, cursor)
        return pieces, gaps, cursor

    def render(
        self, version: Optional[int] = None
    ) -> Tuple[List[Piece], List[GapMarker], int]:
        """渲染某版本的完整稿件。

        返回 (存活片段, 缝标记, 稿件总采样数)，按稿件顺序排列。
        传 None 或当前版本即当前稿；历史版本通过节点/墓碑上的版本号过滤。
        """
        if version is None:
            version = self.current_version
        pieces: List[Piece] = []
        gaps: List[GapMarker] = []
        offset = 0

        roots = [
            n for n in self.nodes.values() if n.anchor in (("head",), ("tail",))
        ]
        # head 缝：后插入的位于更前面（缝在稿件最前面，新插入挤在旧内容之前），
        # 同缝多次插入仍由受理序号 seq 唯一确定次序（seq 大者在前）。
        # tail 缝：后插入的位于更后面（seq 小者在前）。
        head_roots = sorted(
            (n for n in roots if n.anchor == ("head",)), key=lambda n: -n.seq
        )
        tail_roots = sorted(
            (n for n in roots if n.anchor == ("tail",)), key=lambda n: n.seq
        )

        gaps.append((("head",), 0))
        for n in head_roots + tail_roots:
            if n.version > version:
                continue
            p, g, offset = self._render_node(n.node_id, offset, version)
            pieces.extend(p)
            gaps.extend(g)
        gaps.append((("tail",), offset))
        return pieces, gaps, offset

    # ------------------------------------------------------------------ #
    # 坐标解析
    # ------------------------------------------------------------------ #
    def resolve_gap(self, draft_pos: int, version: int) -> Anchor:
        """把“稿件坐标 draft_pos 处的缝”解析为稳定锚点。

        插入只能发生在两个采样之间。该方法只依赖渲染出的区间片段做反推，
        不枚举采样位置，因此与采样总数无关：

        * 坐标 0            -> ("head",)
        * 坐标 == 稿件总长  -> ("tail",)
        * 落在某片段内部   -> ("at", 该片段 node_id, 对应源偏移)
        * 落在片段边界     -> 优先复用该位置已实体化的锚点缝，
          没有则锚到右侧片段的起点；邻居后来被删，锚点身份依然存在。
        """
        pieces, gaps, total = self.render(version)
        if draft_pos < 0 or draft_pos > total:
            raise ValueError(
                f"稿件坐标 {draft_pos} 超出缝隙范围 [0, {total}]"
            )
        if draft_pos == 0:
            return ("head",)
        if draft_pos == total:
            return ("tail",)

        # 已实体化的锚点缝优先（保证同一原缝反复插入时锚点身份不变）
        for anchor, off in gaps:
            if off == draft_pos and len(anchor) == 3:
                return anchor

        for node_id, src_s, src_e, off in pieces:
            piece_end = off + (src_e - src_s)
            if off <= draft_pos < piece_end:
                return ("at", node_id, src_s + (draft_pos - off))
            if draft_pos == piece_end:
                # 边界：锚到右侧片段（循环继续即会命中），避免锚在片段末端
                continue
        raise ValueError(f"稿件坐标 {draft_pos} 不是有效插入缝隙（稿件长度 {total}）")

    def resolve_range(
        self, draft_start: int, draft_end: int, version: int
    ) -> List[Tuple[int, List[Tuple[int, int]]]]:
        """把稿件坐标上的半开区间解析为 (node_id, 源区间列表) 目标集合。

        旧版本请求的坐标在 *请求所依据的版本* 上解析，得到的是实例身份 +
        源采样坐标；之后只对这些实例叠加墓碑，天然不会触及后来才插入的实例。
        """
        if draft_start < 0 or draft_end <= draft_start:
            raise ValueError(f"非法删除区间 [{draft_start}, {draft_end})")
        pieces, _, total = self.render(version)
        if draft_end > total:
            raise ValueError(f"删除区间 [{draft_start}, {draft_end}) 超出稿件长度 {total}")
        per_node: Dict[int, List[Tuple[int, int]]] = {}
        for node_id, src_s, src_e, off in pieces:
            piece_end = off + (src_e - src_s)
            if piece_end <= draft_start:
                continue
            if off >= draft_end:
                break
            lo = max(draft_start, off)
            hi = min(draft_end, piece_end)
            shift = src_s - off
            per_node.setdefault(node_id, []).append((lo + shift, hi + shift))
        if not per_node:
            raise ValueError("删除区间没有命中任何存活录音实例")
        return [(nid, merge_intervals(ivs)) for nid, ivs in sorted(per_node.items())]

    def resolve_range_ordered(
        self, draft_start: int, draft_end: int, version: int
    ) -> List[Tuple[int, int, int]]:
        """解析稿件区间，保留稿件顺序，逐片段返回 (node_id, 源起点, 源终点)。

        复核需要这个顺序：同一节点被早先插入切成两段时，
        分组合并会丢掉“中间夹过别的实例”这一事实。
        """
        if draft_start < 0 or draft_end <= draft_start:
            raise ValueError(f"非法区间 [{draft_start}, {draft_end})")
        pieces, _gaps, total = self.render(version)
        if draft_end > total:
            raise ValueError(f"区间 [{draft_start}, {draft_end}) 超出稿件长度 {total}")
        ordered: List[Tuple[int, int, int]] = []
        for node_id, src_s, src_e, off in pieces:
            piece_end = off + (src_e - src_s)
            if piece_end <= draft_start:
                continue
            if off >= draft_end:
                break
            lo = max(draft_start, off)
            hi = min(draft_end, piece_end)
            shift = src_s - off
            ordered.append((node_id, lo + shift, hi + shift))
        if not ordered:
            raise ValueError("区间没有命中任何存活录音实例")
        return ordered

    # ------------------------------------------------------------------ #
    # 变更应用
    # ------------------------------------------------------------------ #
    def validate_anchor(self, anchor: Anchor) -> None:
        if anchor in (("head",), ("tail",)):
            return
        if (
            len(anchor) == 3
            and anchor[0] == "at"
            and isinstance(anchor[1], int)
            and isinstance(anchor[2], int)
        ):
            node = self.nodes.get(anchor[1])
            if node is None:
                raise ValueError(f"锚点引用了未知实例 {anchor[1]}")
            if not (node.start <= anchor[2] <= node.end):
                raise ValueError(
                    f"缝偏移 {anchor[2]} 不在实例 [{node.start}, {node.end}) 内"
                )
            return
        raise ValueError(f"非法缝隙锚点 {anchor!r}")

    def apply_insert(
        self, source_id: str, start: int, end: int, anchor: Anchor, version: int
    ) -> Node:
        validate_half_open(start, end)
        self.validate_anchor(anchor)
        node = Node(
            node_id=self._next_id,
            source_id=source_id,
            start=start,
            end=end,
            anchor=anchor,
            seq=self._next_seq,
            version=version,
        )
        self._next_id += 1
        self._next_seq += 1
        self.nodes[node.node_id] = node
        return node

    def apply_delete(
        self, targets: List[Tuple[int, List[Tuple[int, int]]]], version: int
    ) -> None:
        """在目标实例上叠加墓碑（幂等：已删部分合并即可）。"""
        for node_id, ivs in targets:
            if node_id not in self.nodes:
                raise ValueError(f"未知实例 {node_id}")
            prev = self.tombstones.get(node_id, [])
            prev_ivs = [(s, e) for (s, e, _tv) in prev]
            first_version = {(s, e): tv for (s, e, tv) in prev}
            merged = merge_intervals(prev_ivs + ivs)
            self.tombstones[node_id] = [
                (s, e, first_version.get((s, e), version)) for s, e in merged
            ]

    def length(self, version: Optional[int] = None) -> int:
        return self.render(version)[2]
