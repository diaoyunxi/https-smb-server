"""上传链路评审意见回归用例（本地 pytest 运行，CI 仅做 ruff 检查）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core.filesystem as fs  # noqa: E402


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    chunks = root / ".chunks"
    chunks.mkdir()
    monkeypatch.setattr(fs, "BASE_DIR", root)
    monkeypatch.setattr(fs, "TEMP_CHUNK_DIR", chunks)
    return root, chunks


def _init_session(storage, name="out.bin", size=6, hash_value=""):
    return fs.init_chunk_upload("", name, size, 2, hash_value)["upload_id"]


def test_simple_upload_does_not_follow_external_symlink(storage, tmp_path):
    root, _ = storage
    outside = tmp_path / "outside.txt"
    outside.write_text("original", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="根目录"):
        fs.simple_upload("", "link.txt", b"pwned", overwrite=True)
    assert outside.read_text(encoding="utf-8") == "original"


def test_simple_upload_cannot_rewrite_chunk_metadata(storage):
    _, chunks = storage
    uid = _init_session(storage)
    with pytest.raises(ValueError, match="分块会话目录"):
        fs.simple_upload(f".chunks/{uid}", ".meta.json", b"{}", overwrite=True)
    assert (chunks / uid / ".meta.json").exists()


def test_completion_revalidates_metadata_filename(storage, tmp_path):
    uid = _init_session(storage)
    meta_path = tmp_path / "data" / ".chunks" / uid / ".meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["file_name"] = "../pwned.txt"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    fs.upload_chunk(uid, 0, b"abc")
    fs.upload_chunk(uid, 1, b"def")
    with pytest.raises(ValueError):
        fs.complete_chunk_upload(uid)
    assert not (tmp_path / "pwned.txt").exists()
    assert not (tmp_path / "data" / "pwned.txt").exists()


def test_completion_checks_combined_chunk_size(storage):
    uid = _init_session(storage, size=100)
    fs.upload_chunk(uid, 0, b"abc")
    fs.upload_chunk(uid, 1, b"def")
    with pytest.raises(OSError, match="分块总大小不符"):
        fs.complete_chunk_upload(uid)


def test_chunk_indices_must_be_contiguous(storage, tmp_path):
    uid = _init_session(storage, size=6)
    session = tmp_path / "data" / ".chunks" / uid
    (session / "chunk_000000").write_bytes(b"abc")
    (session / "chunk_000005").write_bytes(b"def")
    with pytest.raises(OSError, match="分块索引不连续"):
        fs.complete_chunk_upload(uid)


def test_merge_uses_temp_file_and_keeps_existing_target_on_hash_mismatch(storage):
    root, _ = storage
    (root / "out.bin").write_bytes(b"OLD-CONTENT")
    uid = _init_session(storage, size=6, hash_value="0" * 32)
    fs.upload_chunk(uid, 0, b"abc")
    fs.upload_chunk(uid, 1, b"def")
    with pytest.raises(ValueError, match="文件校验失败"):
        fs.complete_chunk_upload(uid)
    assert (root / "out.bin").read_bytes() == b"OLD-CONTENT"
    assert not list(root.glob(".upload_tmp_*"))


def test_successful_merge_and_idempotent_retry(storage):
    root, _ = storage
    digest = hashlib.md5(b"abcdef").hexdigest()  # noqa: S324 - 与服务端 MD5 秒传校验一致
    uid = _init_session(storage, size=6, hash_value=digest)
    fs.upload_chunk(uid, 0, b"abc")
    fs.upload_chunk(uid, 1, b"def")
    first = fs.complete_chunk_upload(uid)
    assert (root / "out.bin").read_bytes() == b"abcdef"
    assert first["hash_match"] is True
    # 首次响应丢失后重试：返回已提交的结果，而不是"会话不存在"
    second = fs.complete_chunk_upload(uid)
    assert second == first


def test_readonly_upload_endpoints_do_not_create_session_dirs(storage):
    _, chunks = storage
    uid = "a" * 32
    with pytest.raises(FileNotFoundError):
        fs.get_upload_status(uid)
    assert not (chunks / uid).exists()

    assert fs.cancel_chunk_upload(uid)["status"] == "cancelled"
    assert not (chunks / uid).exists()

    with pytest.raises(FileNotFoundError):
        fs.complete_chunk_upload(uid)


def test_cleanup_expired_uploads_keeps_completed_record_for_retry(storage, monkeypatch):
    _, chunks = storage
    digest = hashlib.md5(b"abcdef").hexdigest()  # noqa: S324 - 与服务端 MD5 秒传校验一致
    uid = _init_session(storage, size=6, hash_value=digest)
    fs.upload_chunk(uid, 0, b"abc")
    fs.upload_chunk(uid, 1, b"def")
    first = fs.complete_chunk_upload(uid)
    assert (chunks / uid / ".completed.json").exists()

    fs.cleanup_expired_uploads()
    assert (chunks / uid / ".completed.json").exists()
    assert fs.complete_chunk_upload(uid) == first

    import core.config as config

    monkeypatch.setattr(config, "CHUNK_UPLOAD_EXPIRY_SECONDS", 0)
    fs.cleanup_expired_uploads()
    assert not (chunks / uid).exists()


def test_non_recursive_delete_keeps_dir_with_only_hidden_files(storage):
    root, _ = storage
    hidden = root / "private"
    hidden.mkdir()
    (hidden / ".secret").write_text("keep", encoding="utf-8")
    with pytest.raises(OSError, match="目录非空"):
        fs.delete_path("private", recursive=False)
    assert (hidden / ".secret").read_text(encoding="utf-8") == "keep"


def test_read_limited_stops_streaming_at_limit(monkeypatch):
    from fastapi import HTTPException

    import server.routes.upload as upload

    class FakeFile:
        def __init__(self, pieces):
            self.pieces = list(pieces)
            self.calls = 0
            self.sizes = []

        async def read(self, n):
            self.calls += 1
            self.sizes.append(n)
            return self.pieces.pop(0) if self.pieces else b""

    monkeypatch.setattr(upload, "MAX_UPLOAD_SIZE", 10)
    f = FakeFile([b"12345", b"67890", b"SHOULD-NOT-BE-BUFFERED"])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(upload._read_limited(f))
    assert exc.value.status_code == 413
    assert f.calls == 3  # 第三块只读了「剩余额度 + 1」字节即判定超限
    assert f.sizes == [11, 6, 1]  # 按剩余额度收敛，不缓冲超限块

    ok = FakeFile([b"12345", b"67890", b""])
    assert asyncio.run(upload._read_limited(ok)) == b"1234567890"


def test_api_simple_upload_keeps_413(monkeypatch):
    from fastapi import HTTPException

    import server.routes.upload as upload

    class FakeFile:
        def __init__(self):
            self.filename = "a.txt"

        async def read(self, _n):
            return b"x" * 20

    monkeypatch.setattr(upload, "MAX_UPLOAD_SIZE", 5)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(upload.api_simple_upload("", FakeFile(), False))
    assert exc.value.status_code == 413
