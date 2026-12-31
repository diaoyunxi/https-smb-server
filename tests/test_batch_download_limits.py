"""批量下载 ZIP 打包限额的回归用例。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402

import core.filesystem as fs  # noqa: E402
import server.routes.download as download  # noqa: E402


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    (root / "a.txt").write_bytes(b"a" * 10)
    (root / "b.txt").write_bytes(b"b" * 10)
    sub = root / "sub"
    sub.mkdir()
    (sub / "c.txt").write_bytes(b"c" * 10)
    (sub / "d.txt").write_bytes(b"d" * 10)
    monkeypatch.setattr(fs, "BASE_DIR", root)
    return root


def test_batch_download_rejects_too_many_files(storage, monkeypatch):
    monkeypatch.setattr(download, "MAX_BATCH_ZIP_FILES", 1)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(download.api_download_batch("a.txt,b.txt"))
    assert exc.value.status_code == 413


def test_batch_download_rejects_too_many_bytes(storage, monkeypatch):
    monkeypatch.setattr(download, "MAX_BATCH_ZIP_BYTES", 15)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(download.api_download_batch("a.txt,b.txt"))
    assert exc.value.status_code == 413


def test_batch_download_counts_files_inside_directories(storage, monkeypatch):
    monkeypatch.setattr(download, "MAX_BATCH_ZIP_FILES", 1)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(download.api_download_batch("sub"))
    assert exc.value.status_code == 413


def test_batch_download_within_limit_still_works(storage):
    response = asyncio.run(download.api_download_batch("a.txt,b.txt"))
    assert response.status_code == 200
