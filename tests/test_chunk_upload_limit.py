"""分块上传接口的流式限额回归用例。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server.routes.upload as upload  # noqa: E402


class FakeFile:
    def __init__(self, pieces):
        self.pieces = list(pieces)
        self.calls = 0
        self.sizes = []

    async def read(self, n):
        self.calls += 1
        self.sizes.append(n)
        return self.pieces.pop(0) if self.pieces else b""


def test_chunk_read_stops_at_limit():
    f = FakeFile([b"12345", b"67890", b"SHOULD-NOT-BE-BUFFERED"])
    with pytest.raises(upload.HTTPException) as exc:
        asyncio.run(upload._read_limited_with_limit(f, 10))
    assert exc.value.status_code == 413
    assert f.calls == 3
    assert f.sizes == [11, 6, 1]


def test_chunk_read_returns_data_within_limit():
    f = FakeFile([b"abc", b"def", b""])
    assert asyncio.run(upload._read_limited_with_limit(f, 10)) == b"abcdef"


def test_api_upload_chunk_rejects_oversized_chunk_without_calling_filesystem(monkeypatch):
    monkeypatch.setattr(upload, "CHUNK_SIZE", 10)
    called = []
    monkeypatch.setattr(upload, "upload_chunk", lambda *args: called.append(args))
    with pytest.raises(upload.HTTPException) as exc:
        asyncio.run(upload.api_upload_chunk("session", 0, FakeFile([b"x" * 12, b""])))
    assert exc.value.status_code == 413
    assert called == []


def test_api_upload_chunk_passes_bounded_data(monkeypatch):
    monkeypatch.setattr(upload, "CHUNK_SIZE", 10)
    received = []
    monkeypatch.setattr(
        upload,
        "upload_chunk",
        lambda uid, idx, data: (received.append(data), {"uploaded_chunks": 1})[1],
    )
    result = asyncio.run(upload.api_upload_chunk("session", 0, FakeFile([b"abc", b""])))
    assert received == [b"abc"]
    assert result["success"] is True
