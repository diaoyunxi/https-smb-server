"""下载接口的 Range 请求回归用例（本地 pytest 运行）。

覆盖后缀范围、end 越界截断、开放区间、多范围忽略与不可满足范围。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core.filesystem as fs  # noqa: E402
from server.routes.download import router  # noqa: E402

DATA = b"0123456789"  # 10 字节


@pytest.fixture
def client(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    (root / "sample.bin").write_bytes(DATA)
    monkeypatch.setattr(fs, "BASE_DIR", root)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def get(client, range_value):
    return client.get("/api/download/file", params={"path": "sample.bin"},
                      headers={"Range": range_value})


def test_suffix_range(client):
    res = get(client, "bytes=-4")
    assert res.status_code == 206
    assert res.content == b"6789"
    assert res.headers["Content-Range"] == "bytes 6-9/10"


def test_end_beyond_file_is_clamped(client):
    res = get(client, "bytes=2-999")
    assert res.status_code == 206
    assert res.content == b"23456789"
    assert res.headers["Content-Range"] == "bytes 2-9/10"


def test_open_ended_range(client):
    res = get(client, "bytes=8-")
    assert res.status_code == 206
    assert res.content == b"89"


def test_multiple_ranges_do_not_return_400(client):
    # 多范围不在自定义解析范围内，交给完整下载路径处理，不能变成 400
    res = get(client, "bytes=0-1, 4-5")
    assert res.status_code != 400
    assert res.status_code in (200, 206)


def test_unsatisfiable_range(client):
    res = get(client, "bytes=10-")
    assert res.status_code == 416
    assert res.headers["Content-Range"] == "bytes */10"


def test_suffix_larger_than_file(client):
    res = get(client, "bytes=-999")
    assert res.status_code == 206
    assert res.content == DATA
