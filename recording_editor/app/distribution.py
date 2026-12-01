"""渠道目录同步的纯领域运算。

目录条目只有目录元数据：节目编号、节目版号、正式发布编号。
一个节目在一个渠道上至多出现一条条目；条目是否存在完全由
“节目当前版所用发布”与“当时有效的许可”匹配决定。

本模块不接触数据库与网络，便于单独测试。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, List, Sequence, Tuple


@dataclass(frozen=True)
class CatalogEntry:
    """渠道目录中的一条节目条目（协议只交换目录元数据）。"""

    program_id: int
    revision_no: int
    publication_id: int

    def to_dict(self) -> dict:
        return {
            "program_id": self.program_id,
            "revision_no": self.revision_no,
            "publication_id": self.publication_id,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "CatalogEntry":
        return cls(
            program_id=int(raw["program_id"]),
            revision_no=int(raw["revision_no"]),
            publication_id=int(raw["publication_id"]),
        )


@dataclass(frozen=True)
class License:
    """一条发行许可：针对某渠道上某节目的某个正式发布，UTC 半开区间生效。"""

    channel_id: str
    program_id: int
    publication_id: int
    effective_start: datetime
    effective_end: datetime
    revoked: bool = False

    def valid_at(self, moment: datetime) -> bool:
        """许可在 ``moment`` 是否有效：未撤销且 start <= moment < end。"""
        if self.revoked:
            return False
        return self.effective_start <= moment < self.effective_end


def canonical_catalog(entries: Iterable[CatalogEntry]) -> str:
    """目录内容的规范化序列化。

    同一组条目无论传入顺序如何都得到同一串；编号一旦绑定内容即不可变，
    渠道端也按同样的规范化结果判同号同内容。
    """
    ordered = sorted(entries, key=lambda e: e.program_id)
    return json.dumps(
        [e.to_dict() for e in ordered],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def canonical_entries(entries: Sequence[dict]) -> str:
    """合作方返回条目的规范化（字段缺失/类型错误会抛 KeyError/ValueError）。"""
    return canonical_catalog([CatalogEntry.from_dict(e) for e in entries])


def desired_catalog(
    programs: Sequence[Tuple[int, int, int]],
    licenses: Sequence[License],
    channel_id: str,
    now: datetime,
) -> List[CatalogEntry]:
    """计算某渠道在 ``now`` 时刻应当展示的完整目录。

    ``programs`` 为 (program_id, current_revision, current_publication_id)。
    仅当节目当前版所用发布在该渠道上至少有一条当时有效的许可时，
    该节目才产生一条条目；每个节目至多一条。
    """
    result: List[CatalogEntry] = []
    for program_id, revision_no, publication_id in sorted(programs):
        matched = any(
            lic.channel_id == channel_id
            and lic.program_id == program_id
            and lic.publication_id == publication_id
            and lic.valid_at(now)
            for lic in licenses
        )
        if matched:
            result.append(
                CatalogEntry(
                    program_id=program_id,
                    revision_no=revision_no,
                    publication_id=publication_id,
                )
            )
    return result
