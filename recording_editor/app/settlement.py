"""收益结算的纯领域运算。

所有金额都是整数分；权属与分账全部在采样区间上运算，绝不逐采样展开，
因此数亿采样的发布快照与几十采样一样只需要少量整数区间运算。

核心规则
========

* 权属按 *音源坐标*（``source_id`` + 半开区间）登记；一次登记/更正提交
  一组互不重叠的区间，组内区间整体替换该范围内的旧权属，组外权属不变。
* 每个区间的份额用整数基点表示，合计必须正好 10000。
* 每笔到账按发布快照里的 *片段实例* 分账：同一音源出现两次就计算两次；
  某个采样若没有任何权属登记，则计入待认领款。
* 每位权利人与待认领款先汇总精确分式，再向下取整；余分按小数余量从大到小
  各补 1 分，余量相同按权利人编号字典序，待认领款在余量相同时排最后。
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from fractions import Fraction
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# 待认领款在内部使用的保留编号；真实权利人不得使用该编号开单。
UNCLAIMED_ID = "__unclaimed__"
BASIS_POINTS_TOTAL = 10_000

# 金额分式一律以 Fraction 精确计算；即便一次到账覆盖数亿采样，
# 也只是少量大整数运算，绝不逐采样展开。
assert Fraction(1, 3) + Fraction(1, 3) + Fraction(1, 3) == 1


@dataclass(frozen=True)
class Share:
    holder_id: str
    basis_points: int


@dataclass(frozen=True)
class OwnershipSpan:
    source_id: str
    start: int
    end: int
    shares: Tuple[Share, ...]


@dataclass
class SplitResult:
    # holder_id -> 整数分；不含待认领款
    allocations: Dict[str, int]
    unclaimed_cents: int

    @property
    def total_cents(self) -> int:
        return sum(self.allocations.values()) + self.unclaimed_cents


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_share_list(shares: Sequence[Share]) -> None:
    if not shares:
        raise ValueError("每个权属区间至少需要一位权利人")
    seen: set[str] = set()
    total = 0
    for share in shares:
        if not isinstance(share.holder_id, str) or not share.holder_id.strip():
            raise ValueError("权利人编号不能为空")
        if share.holder_id == UNCLAIMED_ID:
            raise ValueError(f"权利人编号 {UNCLAIMED_ID} 为待认领款保留值")
        if share.holder_id in seen:
            raise ValueError(f"同一区间的权利人编号重复：{share.holder_id}")
        seen.add(share.holder_id)
        if not _is_int(share.basis_points) or not (
            1 <= share.basis_points <= BASIS_POINTS_TOTAL
        ):
            raise ValueError(
                f"权利人 {share.holder_id} 的基点必须是 1..{BASIS_POINTS_TOTAL} 的整数"
            )
        total += share.basis_points
    if total != BASIS_POINTS_TOTAL:
        raise ValueError(
            f"同一区间各权利人份额合计必须为 {BASIS_POINTS_TOTAL} 基点，当前为 {total}"
        )


def validate_batch(spans: Sequence[OwnershipSpan]) -> None:
    """校验一次权属登记/更正提交的区间组（组内同一音源不得重叠）。"""
    if not spans:
        raise ValueError("权属登记至少需要一个区间")
    by_source: Dict[str, List[OwnershipSpan]] = {}
    for span in spans:
        if not isinstance(span.source_id, str) or not span.source_id.strip():
            raise ValueError("音源编号不能为空")
        if not _is_int(span.start) or not _is_int(span.end):
            raise ValueError("采样坐标必须为整数")
        if span.start < 0 or span.end <= span.start:
            raise ValueError(
                f"非法半开区间 [{span.start}, {span.end})：要求 0 <= start < end"
            )
        validate_share_list(span.shares)
        by_source.setdefault(span.source_id, []).append(span)
    for source_id, items in by_source.items():
        ordered = sorted(items, key=lambda s: (s.start, s.end))
        for prev, cur in zip(ordered, ordered[1:]):
            if cur.start < prev.end:
                raise ValueError(
                    f"音源 {source_id} 的权属区间 "
                    f"[{prev.start}, {prev.end}) 与 [{cur.start}, {cur.end}) 重叠"
                )


def apply_batch(
    current: Mapping[str, Sequence[OwnershipSpan]],
    batch: Sequence[OwnershipSpan],
) -> Dict[str, List[OwnershipSpan]]:
    """把一批更正应用到当前权属状态。

    批次内区间互不重叠；每个新区间整体替换它覆盖到的旧权属（旧区间被交叠
    部分切开，未覆盖部分保留），批次之外不受影响。
    """
    result: Dict[str, List[OwnershipSpan]] = {
        source: list(spans) for source, spans in current.items()
    }
    for incoming in batch:
        remaining: List[OwnershipSpan] = []
        for existing in result.get(incoming.source_id, []):
            if existing.end <= incoming.start or existing.start >= incoming.end:
                remaining.append(existing)
                continue
            if existing.start < incoming.start:
                remaining.append(
                    OwnershipSpan(
                        existing.source_id,
                        existing.start,
                        incoming.start,
                        existing.shares,
                    )
                )
            if existing.end > incoming.end:
                remaining.append(
                    OwnershipSpan(
                        existing.source_id,
                        incoming.end,
                        existing.end,
                        existing.shares,
                    )
                )
        remaining.append(incoming)
        remaining.sort(key=lambda s: (s.start, s.end))
        result[incoming.source_id] = remaining
    return {source: spans for source, spans in result.items() if spans}


def _floor(fraction: Fraction) -> int:
    return fraction.numerator // fraction.denominator


def split_payment(
    amount_cents: int,
    total_samples: int,
    pieces: Sequence[Tuple[str, int, int]],
    ownership: Mapping[str, Sequence[OwnershipSpan]],
) -> SplitResult:
    """按发布快照片段与当前权属精确分账。

    pieces: [(source_id, source_start, source_end), ...]，按快照顺序；
            同一片段（同一音源区间）出现两次就会计算两次。
    total_samples: 发布快照的总采样数；每个采样等权。
    """
    if not _is_int(amount_cents) or amount_cents <= 0:
        raise ValueError("到账金额必须为正整数分")
    if not _is_int(total_samples) or total_samples <= 0:
        raise ValueError("空发布不能登记到账")
    if not pieces:
        raise ValueError("空发布不能登记到账")

    piece_len_sum = sum(end - start for _sid, start, end in pieces)
    if piece_len_sum != total_samples:
        raise ValueError(
            f"发布快照采样数不一致：声明 {total_samples}，片段合计 {piece_len_sum}"
        )

    # 精确分式：分母统一为 total_samples * 10000。
    exact: Dict[str, Fraction] = {}
    denominator = total_samples * BASIS_POINTS_TOTAL

    # 每个音源的权属区间按起点排序，查询时二分定位。
    spans_by_source: Dict[str, List[OwnershipSpan]] = {}
    starts_by_source: Dict[str, List[int]] = {}
    for source_id, spans in ownership.items():
        ordered = sorted(spans, key=lambda s: (s.start, s.end))
        spans_by_source[source_id] = ordered
        starts_by_source[source_id] = [s.start for s in ordered]

    for source_id, source_start, source_end in pieces:
        length = source_end - source_start
        if length <= 0:
            continue
        spans = spans_by_source.get(source_id, [])
        starts = starts_by_source.get(source_id, [])
        # 先定位可能覆盖 piece 起点的区间，再向后扫。
        idx = max(bisect_left(starts, source_start) - 1, 0)
        covered = 0
        while idx < len(spans) and spans[idx].start < source_end:
            span = spans[idx]
            idx += 1
            if span.end <= source_start:
                continue
            lo = max(span.start, source_start)
            hi = min(span.end, source_end)
            overlap = hi - lo
            if overlap <= 0:
                continue
            covered += overlap
            for share in span.shares:
                exact[share.holder_id] = exact.get(share.holder_id, Fraction(0)) + (
                    Fraction(amount_cents * overlap * share.basis_points, denominator)
                )
            if covered >= length:
                break
        if covered > length:  # 防御：当前权属状态应互不重叠
            raise ValueError(f"音源 {source_id} 存在重叠权属，无法唯一分账")
        unclaimed = length - covered
        if unclaimed:
            exact[UNCLAIMED_ID] = exact.get(UNCLAIMED_ID, Fraction(0)) + Fraction(
                amount_cents * unclaimed, total_samples
            )

    floors: Dict[str, int] = {}
    remainders: Dict[str, Fraction] = {}
    for recipient, value in exact.items():
        floors[recipient] = _floor(value)
        remainders[recipient] = value - floors[recipient]

    # 精确份额之和必须正好等于到账金额；否则说明快照/权属状态异常。
    if sum(exact.values()) != amount_cents:
        raise ValueError("分账精确份额之和与到账金额不一致")

    remaining_cents = amount_cents - sum(floors.values())
    if remaining_cents < 0 or remaining_cents >= len(exact):
        # 精确份额之和应恰为 amount_cents；不满足说明输入状态异常。
        raise ValueError("分账精确份额异常，无法分配余分")

    # 余量降序；余量相同按权利人编号字典序；待认领款在余量相同时排最后。
    order = sorted(
        exact.keys(),
        key=lambda rid: (
            -remainders[rid],
            1 if rid == UNCLAIMED_ID else 0,
            "" if rid == UNCLAIMED_ID else rid,
        ),
    )
    for recipient in order[:remaining_cents]:
        floors[recipient] += 1

    allocations = {
        rid: cents
        for rid, cents in floors.items()
        if rid != UNCLAIMED_ID and cents > 0
    }
    return SplitResult(
        allocations=allocations,
        unclaimed_cents=max(0, floors.get(UNCLAIMED_ID, 0)),
    )


def iter_piece_sources(
    snapshot_pieces: Iterable[Mapping[str, object]],
) -> List[Tuple[str, int, int]]:
    """从发布快照 JSON 中提取分账所需的 (source_id, start, end)。"""
    pieces: List[Tuple[str, int, int]] = []
    for piece in snapshot_pieces:
        pieces.append(
            (
                str(piece["source_id"]),
                int(piece["source_start"]),
                int(piece["source_end"]),
            )
        )
    return pieces
