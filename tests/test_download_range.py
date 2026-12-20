"""下载 Range 解析的回归用例。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.routes.download import _parse_range  # noqa: E402


def test_end_beyond_file_size_is_clamped():
    # RFC 7233：last-byte-pos 大于文件长度时按文件末尾处理，不应返回 416
    assert _parse_range("bytes=0-999999", 100) == (0, 99)
    assert _parse_range("bytes=50-200", 100) == (50, 99)


def test_open_ended_range():
    assert _parse_range("bytes=30-", 100) == (30, 99)


def test_suffix_range():
    assert _parse_range("bytes=-20", 100) == (80, 99)
    assert _parse_range("bytes=-500", 100) == (0, 99)


@pytest.mark.parametrize(
    "header",
    [
        "bytes=100-",
        "bytes=50-40",
        "bytes=200-300",
        "bytes=-0",
        "bytes=-",
        "bytes=abc-10",
        "bytes=0-abc",
        "items=0-10",
        "bytes=0-10,20-30",
        "bytes=0-1-2",
    ],
)
def test_invalid_ranges_are_rejected(header):
    with pytest.raises(ValueError):
        _parse_range(header, 100)
