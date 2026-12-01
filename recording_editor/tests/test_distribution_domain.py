"""渠道目录领域纯函数测试（不接触数据库与网络）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.distribution import (
    CatalogEntry,
    License,
    canonical_catalog,
    desired_catalog,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _lic(channel, program, publication, start=NOW, end=NOW + timedelta(days=1),
         revoked=False):
    return License(channel, program, publication, start, end, revoked)


def test_license_window_is_half_open_utc():
    lic = _lic("c", 1, 10)
    assert lic.valid_at(NOW) is True
    assert lic.valid_at(NOW + timedelta(seconds=1)) is True
    # 结束点不含
    assert lic.valid_at(NOW + timedelta(days=1)) is False
    # 开始点之前
    assert lic.valid_at(NOW - timedelta(seconds=1)) is False


def test_revoked_license_never_valid():
    lic = _lic("c", 1, 10, revoked=True)
    assert lic.valid_at(NOW) is False


def test_desired_catalog_requires_channel_program_publication_and_window():
    programs = [(1, 2, 10), (2, 1, 20)]
    licenses = [
        _lic("ch-a", 1, 10),                       # 完全匹配
        _lic("ch-b", 1, 10),                       # 渠道不符
        _lic("ch-a", 1, 11),                       # 发布不符
        _lic("ch-a", 2, 20, start=NOW + timedelta(hours=1)),  # 未生效
    ]
    entries = desired_catalog(programs, licenses, "ch-a", NOW)
    assert entries == [CatalogEntry(1, 2, 10)]


def test_one_entry_per_program_with_multiple_matching_licenses():
    programs = [(1, 1, 10)]
    licenses = [_lic("ch-a", 1, 10), _lic("ch-a", 1, 10,
                                          end=NOW + timedelta(days=2))]
    entries = desired_catalog(programs, licenses, "ch-a", NOW)
    assert len(entries) == 1


def test_revoked_license_removes_entry_but_others_keep_it():
    programs = [(1, 1, 10)]
    licenses = [
        _lic("ch-a", 1, 10),
        _lic("ch-a", 1, 10, end=NOW + timedelta(days=3), revoked=True),
    ]
    assert desired_catalog(programs, licenses, "ch-a", NOW) == [
        CatalogEntry(1, 1, 10)
    ]
    licenses[0] = License("ch-a", 1, 10, NOW, NOW + timedelta(days=1), True)
    assert desired_catalog(programs, licenses, "ch-a", NOW) == []


def test_canonical_catalog_order_independent_and_stable():
    a = [CatalogEntry(2, 1, 20), CatalogEntry(1, 3, 10)]
    b = [CatalogEntry(1, 3, 10), CatalogEntry(2, 1, 20)]
    assert canonical_catalog(a) == canonical_catalog(b)
    assert canonical_catalog([]) == "[]"
    # 内容不同则规范化串不同
    c = [CatalogEntry(1, 3, 11)]
    assert canonical_catalog(c) != canonical_catalog([CatalogEntry(1, 3, 10)])
