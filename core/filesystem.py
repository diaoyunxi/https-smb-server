"""文件系统操作核心模块

提供文件和目录的增删改查、移动、复制、搜索等功能。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from core.config import BASE_DIR, CHUNK_SIZE, MAX_FILENAME_LENGTH, TEMP_CHUNK_DIR

logger = logging.getLogger(__name__)

# 合法的分块上传会话 ID：服务端只生成 uuid4().hex（32 位十六进制）
_UPLOAD_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _safe_path(requested_path: str) -> Path:
    """
    校验并安全化路径，防止目录遍历攻击

    :param requested_path: 用户请求的相对路径
    :return: 安全的绝对路径
    :raises ValueError: 路径不合法时抛出
    """
    base = BASE_DIR.resolve()
    if not requested_path:
        return base
    # 规范化路径
    clean = Path(requested_path).as_posix()
    # 丢弃空段、'.' 段与 '..' 段，避免目录遍历
    parts = [p for p in clean.split("/") if p and p not in (".", "..")]
    safe = base.joinpath(*parts).resolve()
    # 必须用路径语义判断包含关系：字符串 startswith 会把 BASE_DIR 的
    # 同前缀兄弟目录（或指向它们的符号链接）误判为仍在根目录内 (CWE-22)
    if not safe.is_relative_to(base):
        raise ValueError("路径不合法: 不允许访问根目录之外的内容")
    return safe


def _validate_filename(name: str) -> str:
    """
    校验文件名合法性

    :param name: 文件名
    :return: 校验后的文件名
    :raises ValueError: 文件名不合法时抛出
    """
    if not name or not name.strip():
        raise ValueError("文件名不能为空")
    # 移除首尾空格
    name = name.strip()
    if len(name) > MAX_FILENAME_LENGTH:
        raise ValueError(f"文件名过长，最大允许 {MAX_FILENAME_LENGTH} 个字符")
    # 禁止非法字符（Windows和Linux兼容）
    illegal = '<>:"|?*\x00'
    for ch in illegal:
        if ch in name:
            raise ValueError(f"文件名包含非法字符: '{ch}'")
    # '/' 与 '\\' 不在上面的非法字符集合中，但它们是路径分隔符；
    # 放行会让 simple_upload / init_chunk_upload / rename_path 把文件写到根目录之外 (CWE-22)
    if "/" in name or "\\" in name:
        raise ValueError("文件名不能包含路径分隔符")
    if name in (".", ".."):
        raise ValueError("文件名不能为 '.' 或 '..'")
    return name


def _root() -> Path:
    """存储根目录的绝对路径（BASE_DIR 默认可能是相对路径 ./data）。"""
    return BASE_DIR.resolve()


def _ensure_target_in_root(target: Path) -> Path:
    """解析完整目标路径（含最终组件符号链接），确保写入点仍在存储根内。

    _safe_path 只校验了父目录；若目标本身是指向根外的符号链接，
    open(..., 'wb') 会跟随链接覆盖外部文件 (CWE-59/CWE-22)。
    """
    resolved = target.resolve()
    if not resolved.is_relative_to(_root()):
        raise ValueError("目标路径不在存储根目录内")
    return resolved


def _reject_chunk_session_write(target: Path) -> None:
    """禁止通过简单上传改写分块会话目录（.meta.json / chunk_*）。"""
    if target.is_relative_to(TEMP_CHUNK_DIR.resolve()):
        raise ValueError("不允许通过简单上传写入分块会话目录")


# 按上传会话串行化「分块写入」与「合并完成」，避免重叠请求把半截分块
# 或混合数据发布成最终文件。
_SESSION_LOCKS: dict[str, threading.Lock] = {}
_SESSION_LOCKS_GUARD = threading.Lock()


def _session_lock(upload_id: str) -> threading.Lock:
    with _SESSION_LOCKS_GUARD:
        return _SESSION_LOCKS.setdefault(upload_id, threading.Lock())


def _file_stat(path: Path) -> dict[str, Any]:
    """
    获取文件/目录的元信息

    :param path: 文件路径
    :return: 包含元信息的字典
    """
    stat = path.stat()
    return {
        "name": path.name,
        # _safe_path 返回的是 resolve() 后的绝对路径，而 BASE_DIR 可能是
        # 相对路径（默认 ./data）；两边必须都 resolve，否则 relative_to 抛 ValueError
        "path": str(path.resolve().relative_to(BASE_DIR.resolve()).as_posix())
        if path.resolve() != BASE_DIR.resolve()
        else "/",
        "is_dir": path.is_dir(),
        "size": stat.st_size if path.is_file() else 0,
        "modified": stat.st_mtime,
        "created": stat.st_ctime,
        "extension": path.suffix.lower() if path.is_file() else "",
    }


def list_directory(dir_path: str = "", sort_by: str = "name", sort_order: str = "asc") -> list[dict[str, Any]]:
    """
    列出目录内容

    :param dir_path: 目录相对路径，空字符串表示根目录
    :param sort_by: 排序字段（name/size/modified）
    :param sort_order: 排序方向（asc/desc）
    :return: 文件信息列表
    :raises FileNotFoundError: 目录不存在时抛出
    """
    target = _safe_path(dir_path)
    if not target.exists():
        raise FileNotFoundError(f"目录不存在: {dir_path}")
    if not target.is_dir():
        raise NotADirectoryError(f"不是目录: {dir_path}")

    items = []
    for entry in sorted(target.iterdir()):
        # 跳过临时分块目录
        if entry.resolve() == TEMP_CHUNK_DIR.resolve():
            continue
        # 跳过隐藏文件（以.开头的）
        if entry.name.startswith(".") and entry.name != ".chunks":
            continue
        items.append(_file_stat(entry))

    # 排序
    reverse = sort_order.lower() == "desc"
    key_map = {
        "name": lambda x: x["name"].lower(),
        "size": lambda x: x["size"],
        "modified": lambda x: x["modified"],
    }
    key_func = key_map.get(sort_by.lower(), key_map["name"])
    items.sort(key=key_func, reverse=reverse)

    # 目录优先
    items.sort(key=lambda x: (not x["is_dir"],))

    return items


def create_directory(dir_path: str, name: str) -> dict[str, Any]:
    """
    在指定目录下创建子目录

    :param dir_path: 父目录相对路径
    :param name: 新目录名称
    :return: 新目录的元信息
    """
    name = _validate_filename(name)
    parent = _safe_path(dir_path)
    if not parent.exists():
        raise FileNotFoundError(f"父目录不存在: {dir_path}")
    if not parent.is_dir():
        raise NotADirectoryError(f"不是目录: {dir_path}")

    new_dir = parent / name
    if new_dir.exists():
        raise FileExistsError(f"目录已存在: {name}")
    new_dir.mkdir(parents=False, exist_ok=False)
    return _file_stat(new_dir)


def get_file_info(file_path: str) -> dict[str, Any]:
    """
    获取单个文件/目录的详细信息

    :param file_path: 文件相对路径
    :return: 文件元信息
    """
    target = _safe_path(file_path)
    if not target.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")
    return _file_stat(target)


def delete_path(file_path: str, recursive: bool = False) -> dict[str, Any]:
    """
    删除文件或目录

    :param file_path: 文件相对路径
    :param recursive: 是否递归删除目录
    :return: 删除结果信息
    """
    target = _safe_path(file_path)
    if not target.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")

    info = _file_stat(target)
    # 检查目录是否为空：隐藏文件同样占用目录，不能因为名字以 '.' 开头就忽略，
    # 否则下面的 rmtree 会在未显式 recursive 的情况下连带删掉隐藏内容。
    if target.is_dir() and not recursive and any(target.iterdir()):
        raise OSError(f"目录非空，请使用递归删除: {file_path}")

    if target.is_dir():
        shutil.rmtree(target, ignore_errors=False)
    else:
        target.unlink()
    return {"deleted": True, "name": info["name"], "path": file_path}


def rename_path(file_path: str, new_name: str) -> dict[str, Any]:
    """
    重命名文件或目录

    :param file_path: 文件相对路径
    :param new_name: 新名称
    :return: 重命名后的元信息
    """
    new_name = _validate_filename(new_name)
    target = _safe_path(file_path)
    if not target.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")

    new_path = target.parent / new_name
    if new_path.exists() and new_path != target:
        raise FileExistsError(f"目标名称已存在: {new_name}")

    target.rename(new_path)
    return _file_stat(new_path)


def move_path(src_path: str, dest_dir: str) -> dict[str, Any]:
    """
    移动文件或目录到目标目录

    :param src_path: 源文件相对路径
    :param dest_dir: 目标目录相对路径
    :return: 移动后的元信息
    """
    src = _safe_path(src_path)
    dest = _safe_path(dest_dir)

    if not src.exists():
        raise FileNotFoundError(f"源文件不存在: {src_path}")
    if not dest.exists() or not dest.is_dir():
        raise NotADirectoryError(f"目标目录不存在: {dest_dir}")

    new_path = dest / src.name
    if new_path.exists() and new_path.resolve() != src.resolve():
        raise FileExistsError(f"目标位置已存在同名文件: {src.name}")

    shutil.move(str(src), str(new_path))
    return _file_stat(new_path)


def copy_path(src_path: str, dest_dir: str) -> dict[str, Any]:
    """
    复制文件或目录到目标目录

    :param src_path: 源文件相对路径
    :param dest_dir: 目标目录相对路径
    :return: 复制后的元信息
    """
    src = _safe_path(src_path)
    dest = _safe_path(dest_dir)

    if not src.exists():
        raise FileNotFoundError(f"源文件不存在: {src_path}")
    if not dest.exists() or not dest.is_dir():
        raise NotADirectoryError(f"目标目录不存在: {dest_dir}")

    new_path = dest / src.name
    if new_path.exists():
        raise FileExistsError(f"目标位置已存在同名文件: {src.name}")

    if src.is_dir():
        shutil.copytree(str(src), str(new_path))
    else:
        shutil.copy2(str(src), str(new_path))
    return _file_stat(new_path)


def search_files(query: str, dir_path: str = "", max_results: int = 200) -> list[dict[str, Any]]:
    """
    搜索文件和目录

    :param query: 搜索关键词
    :param dir_path: 搜索起始目录
    :param max_results: 最大返回结果数量，防止大目录搜索导致内存耗尽
    :return: 匹配的文件信息列表（最多 max_results 条）
    """
    target = _safe_path(dir_path)
    if not target.exists():
        raise FileNotFoundError(f"目录不存在: {dir_path}")
    if not target.is_dir():
        raise NotADirectoryError(f"不是目录: {dir_path}")

    query_lower = query.lower()
    results = []
    # 使用列表包装的布尔标志，以便在嵌套函数中修改
    _limit_reached = [False]

    def _walk(directory: Path, depth: int = 0):
        """递归搜索目录"""
        if depth > 20:  # 限制递归深度，防止无限循环
            return
        if _limit_reached[0]:
            return
        try:
            for entry in directory.iterdir():
                if _limit_reached[0]:
                    return
                # 跳过隐藏文件和临时目录
                if entry.name.startswith("."):
                    continue
                if entry.resolve() == TEMP_CHUNK_DIR.resolve():
                    continue
                if query_lower in entry.name.lower():
                    results.append(_file_stat(entry))
                    if len(results) >= max_results:
                        _limit_reached[0] = True
                        return
                if entry.is_dir():
                    _walk(entry, depth + 1)
        except PermissionError:
            logger.debug("搜索跳过无权限目录: %s", target)

    _walk(target)
    return results


def get_storage_info() -> dict[str, Any]:
    """
    获取存储空间信息

    :return: 存储信息字典
    """
    usage = shutil.disk_usage(str(BASE_DIR))
    return {
        "total": usage.total,
        "used": usage.used,
        "free": usage.free,
        "root_path": str(BASE_DIR),
    }


# =====================================================================
# 分块上传相关
# =====================================================================


def _get_chunk_dir(upload_id: str, *, create: bool = True) -> Path:
    """获取分块上传的临时目录

    upload_id 来自外部请求，必须限定为安全 token，否则形如 "../../.." 的 ID
    会让目录逃逸出 TEMP_CHUNK_DIR，cancel/complete 会对任意目录执行 rmtree 或写入 (CWE-22)。
    create=False 用于只读/幂等查询：只校验 ID 并返回路径，不创建目录。
    """
    if not upload_id or not _UPLOAD_ID_RE.fullmatch(upload_id):
        raise ValueError(f"非法的上传会话 ID: {upload_id!r}")
    chunk_dir = TEMP_CHUNK_DIR / upload_id
    if create:
        chunk_dir.mkdir(parents=True, exist_ok=True)
    return chunk_dir


def init_chunk_upload(
    file_path: str, file_name: str, file_size: int, total_chunks: int, file_hash: str = ""
) -> dict[str, Any]:
    """
    初始化分块上传会话

    :param file_path: 目标目录相对路径
    :param file_name: 文件名
    :param file_size: 文件总大小
    :param total_chunks: 总分块数
    :param file_hash: 文件完整MD5（可选，用于秒传判断）
    :return: 上传会话信息
    """
    file_name = _validate_filename(file_name)
    parent = _safe_path(file_path)

    if not parent.exists():
        raise FileNotFoundError(f"目标目录不存在: {file_path}")
    if not parent.is_dir():
        raise NotADirectoryError(f"不是目录: {file_path}")

    target_file = parent / file_name

    # 秒传判断：如果文件已存在且大小和MD5匹配
    if target_file.exists() and target_file.is_file() and file_hash:
        existing_hash = _compute_file_md5(target_file)
        if existing_hash == file_hash and target_file.stat().st_size == file_size:
            return {
                "upload_id": "",
                "status": "instant",
                "message": "秒传成功，文件已存在",
                "file": _file_stat(target_file),
            }

    # 生成上传会话ID
    import uuid

    upload_id = uuid.uuid4().hex

    # 保存会话元信息
    chunk_dir = _get_chunk_dir(upload_id)
    meta = {
        "file_name": file_name,
        "file_path": file_path,
        "file_size": file_size,
        "total_chunks": total_chunks,
        "file_hash": file_hash,
        "created_at": time.time(),
    }
    meta_path = chunk_dir / ".meta.json"
    import json

    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    return {
        "upload_id": upload_id,
        "status": "started",
        "chunk_size": CHUNK_SIZE,
        "message": f"上传会话已创建，共 {total_chunks} 块",
    }


def upload_chunk(upload_id: str, chunk_index: int, chunk_data: bytes) -> dict[str, Any]:
    """
    上传单个分块

    :param upload_id: 上传会话ID
    :param chunk_index: 分块索引（从0开始）
    :param chunk_data: 分块数据
    :return: 上传结果
    """
    import json
    import uuid

    with _session_lock(upload_id):
        chunk_dir = _get_chunk_dir(upload_id)
        meta_path = chunk_dir / ".meta.json"

        if not meta_path.exists():
            raise FileNotFoundError(f"上传会话不存在或已过期: {upload_id}")

        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (json.JSONDecodeError, ValueError) as e:
            raise OSError(f"上传会话元数据损坏: {e}") from e

        if chunk_index < 0 or chunk_index >= meta["total_chunks"]:
            raise ValueError(f"分块索引无效: {chunk_index}（有效范围: 0-{meta['total_chunks'] - 1}）")

        # 校验分块大小，防止磁盘耗尽攻击 (CWE-400)
        if len(chunk_data) > CHUNK_SIZE:
            raise ValueError(f"分块大小超过限制: {len(chunk_data)} > {CHUNK_SIZE} 字节")

        # 先写临时文件再原子替换：重试/并发时 chunk_* 要么是旧快照要么是新快照，
        # 合并过程不会读到写了一半的分块。
        chunk_path = chunk_dir / f"chunk_{chunk_index:06d}"
        tmp_path = chunk_dir / f".tmp_{uuid.uuid4().hex}"
        try:
            with open(tmp_path, "wb") as f:
                f.write(chunk_data)
            os.replace(tmp_path, chunk_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        # 统计已上传分块数
        uploaded_chunks = len(list(chunk_dir.glob("chunk_*")))

    return {
        "upload_id": upload_id,
        "chunk_index": chunk_index,
        "chunk_size": len(chunk_data),
        "uploaded_chunks": uploaded_chunks,
        "total_chunks": meta["total_chunks"],
        "status": "partial" if uploaded_chunks < meta["total_chunks"] else "all_uploaded",
    }


def complete_chunk_upload(upload_id: str) -> dict[str, Any]:
    """
    完成分块上传，合并所有分块

    同一会话的重试会返回首次成功提交的结果（完成记录），不会报"会话不存在"。
    """
    import json
    import uuid

    chunk_dir = _get_chunk_dir(upload_id, create=False)
    meta_path = chunk_dir / ".meta.json"
    completed_path = chunk_dir / ".completed.json"

    with _session_lock(upload_id):
        # 首次完成的响应丢失后客户端重试：直接返回已提交的结果
        if completed_path.exists():
            try:
                with open(completed_path, encoding="utf-8") as f:
                    return json.load(f)["result"]
            except (OSError, ValueError, KeyError, TypeError) as e:
                raise OSError(f"上传完成记录损坏: {e}") from e

        if not meta_path.exists():
            raise FileNotFoundError(f"上传会话不存在或已过期: {upload_id}")

        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (json.JSONDecodeError, ValueError) as e:
            raise OSError(f"上传会话元数据损坏: {e}") from e

        # 会话元数据可能被简单上传改写：必须重新校验 file_name，
        # 并确认完整解析后的目标仍位于存储根内（含最终组件符号链接）。
        file_name = _validate_filename(str(meta["file_name"]))
        parent = _safe_path(meta["file_path"])
        target_file = _ensure_target_in_root(parent / file_name)
        _reject_chunk_session_write(target_file)

        # 合并分块：数量相等还不够，索引必须连续，且总字节数必须等于声明大小
        chunk_files = sorted(chunk_dir.glob("chunk_*"))
        if len(chunk_files) != meta["total_chunks"]:
            raise OSError(f"分块不完整: 已上传 {len(chunk_files)}/{meta['total_chunks']} 块")
        for index, chunk_file in enumerate(chunk_files):
            if chunk_file.name != f"chunk_{index:06d}":
                raise OSError(f"分块索引不连续: 期望 chunk_{index:06d}, 实际 {chunk_file.name}")
        combined_size = sum(cf.stat().st_size for cf in chunk_files)
        if combined_size != meta["file_size"]:
            raise OSError(f"分块总大小不符: 实际 {combined_size}, 声明 {meta['file_size']}")

        # 先合并到目标目录下的临时文件，验证后再原子替换；
        # 中途崩溃或写失败都不会留下半截目标，也不会破坏已有文件。
        tmp_file = parent / f".upload_tmp_{uuid.uuid4().hex}"
        try:
            with open(tmp_file, "wb") as f:
                for chunk_file in chunk_files:
                    with open(chunk_file, "rb") as cf:
                        # 分块读取写入，避免大分块内存占用
                        while True:
                            data = cf.read(CHUNK_SIZE)
                            if not data:
                                break
                            f.write(data)
            if tmp_file.stat().st_size != meta["file_size"]:
                raise OSError("合并结果大小与声明不符")

            actual_hash = None
            if meta.get("file_hash"):
                actual_hash = _compute_file_md5(tmp_file)
                if actual_hash != meta["file_hash"]:
                    raise ValueError(f"文件校验失败: 期望MD5={meta['file_hash']}, 实际MD5={actual_hash}")
            os.replace(tmp_file, target_file)
        finally:
            tmp_file.unlink(missing_ok=True)

        result = {"file": _file_stat(target_file)}
        if meta.get("file_hash"):
            result["hash_match"] = True
            result["actual_hash"] = actual_hash

        # 保留完成记录供重试返回；清理分块与元数据，释放空间。
        with open(completed_path, "w", encoding="utf-8") as f:
            json.dump({"upload_id": upload_id, "result": result}, f, ensure_ascii=False, indent=2)
        meta_path.unlink(missing_ok=True)
        for chunk_file in chunk_files:
            chunk_file.unlink(missing_ok=True)

        return result


def cancel_chunk_upload(upload_id: str) -> dict[str, Any]:
    """
    取消分块上传，清理临时文件

    :param upload_id: 上传会话ID
    :return: 取消结果
    """
    chunk_dir = _get_chunk_dir(upload_id, create=False)
    if chunk_dir.exists():
        shutil.rmtree(chunk_dir, ignore_errors=True)
    return {"upload_id": upload_id, "status": "cancelled"}


# 分块上传会话过期时间（秒），超过此时间的未完成会话将被自动清理
CHUNK_UPLOAD_EXPIRE_SECONDS = 24 * 3600  # 24 小时


def cleanup_stale_uploads() -> dict[str, Any]:
    """
    清理过期的分块上传会话

    遍历 TEMP_CHUNK_DIR 下所有上传会话，删除创建时间超过
    CHUNK_UPLOAD_EXPIRE_SECONDS 的会话目录，防止未完成的
    上传会话长期积累导致磁盘空间泄漏。

    :return: 清理结果（清理数量）
    """
    import json as _json

    if not TEMP_CHUNK_DIR.exists():
        return {"cleaned": 0, "message": "无临时目录"}

    now = time.time()
    cleaned = 0
    errors = 0

    for session_dir in TEMP_CHUNK_DIR.iterdir():
        if not session_dir.is_dir():
            continue

        meta_path = session_dir / ".meta.json"
        completed_path = session_dir / ".completed.json"
        if not meta_path.exists():
            # 已完成会话保留 .completed.json 供 /complete 重试幂等返回；
            # 按完成时间再保留一个过期窗口，不能当作孤儿目录立即删掉。
            if completed_path.exists():
                try:
                    if now - completed_path.stat().st_mtime > CHUNK_UPLOAD_EXPIRE_SECONDS:
                        shutil.rmtree(session_dir, ignore_errors=True)
                        cleaned += 1
                except OSError:
                    shutil.rmtree(session_dir, ignore_errors=True)
                    cleaned += 1
                continue
            # 无元数据的孤立目录，直接清理
            try:
                shutil.rmtree(session_dir, ignore_errors=True)
                cleaned += 1
            except Exception:
                errors += 1
            continue

        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = _json.load(f)
            created_at = meta.get("created_at", 0)
            if now - created_at > CHUNK_UPLOAD_EXPIRE_SECONDS:
                shutil.rmtree(session_dir, ignore_errors=True)
                cleaned += 1
        except Exception:
            # 元数据损坏的会话也清理掉
            shutil.rmtree(session_dir, ignore_errors=True)
            cleaned += 1

    return {"cleaned": cleaned, "errors": errors}


def _compute_file_md5(file_path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    """
    计算文件MD5

    :param file_path: 文件路径
    :param chunk_size: 读取块大小
    :return: MD5十六进制字符串
    """
    md5 = hashlib.md5(usedforsecurity=False)  # S324: 仅用于文件完整性校验，非密码学用途
    with open(file_path, "rb") as f:
        while True:
            data = f.read(chunk_size)
            if not data:
                break
            md5.update(data)
    return md5.hexdigest()


def get_upload_status(upload_id: str) -> dict[str, Any]:
    """
    查询分块上传进度

    :param upload_id: 上传会话ID
    :return: 上传进度信息
    """
    import json

    chunk_dir = _get_chunk_dir(upload_id, create=False)
    meta_path = chunk_dir / ".meta.json"

    if not meta_path.exists():
        raise FileNotFoundError(f"上传会话不存在或已过期: {upload_id}")

    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)

    uploaded_chunks = len(list(chunk_dir.glob("chunk_*")))
    uploaded_size = sum(f.stat().st_size for f in chunk_dir.glob("chunk_*"))

    return {
        "upload_id": upload_id,
        "file_name": meta["file_name"],
        "file_size": meta["file_size"],
        "uploaded_chunks": uploaded_chunks,
        "total_chunks": meta["total_chunks"],
        "uploaded_size": uploaded_size,
        "progress": round(uploaded_chunks / meta["total_chunks"] * 100, 1) if meta["total_chunks"] > 0 else 0,
        "status": "completed" if uploaded_chunks >= meta["total_chunks"] else "uploading",
    }


# =====================================================================
# 简单上传（小文件）
# =====================================================================


def simple_upload(dir_path: str, file_name: str, content: bytes, overwrite: bool = False) -> dict[str, Any]:
    """
    简单文件上传（非分块，适合小文件）

    :param dir_path: 目标目录相对路径
    :param file_name: 文件名
    :param content: 文件内容
    :param overwrite: 是否覆盖已存在文件
    :return: 文件元信息
    """
    file_name = _validate_filename(file_name)
    parent = _safe_path(dir_path)

    if not parent.exists():
        raise FileNotFoundError(f"目标目录不存在: {dir_path}")
    if not parent.is_dir():
        raise NotADirectoryError(f"不是目录: {dir_path}")

    # 完整解析后再打开：目标本身若是指向根外的符号链接，不能跟随写入
    target = _ensure_target_in_root(parent / file_name)
    _reject_chunk_session_write(target)
    if target.exists() and not overwrite:
        raise FileExistsError(f"文件已存在: {file_name}")

    with open(target, "wb") as f:
        f.write(content)

    return _file_stat(target)


# =====================================================================
# 分块上传过期清理
# =====================================================================


def cleanup_expired_uploads() -> int:
    """
    清理过期的未完成分块上传。

    遍历 TEMP_CHUNK_DIR 下所有上传会话，检查 .meta.json 中的 created_at，
    超过 CHUNK_UPLOAD_EXPIRY_SECONDS 的会话将被删除。

    :return: 清理的过期上传数量
    """
    import json

    from core.config import CHUNK_UPLOAD_EXPIRY_SECONDS

    if not TEMP_CHUNK_DIR.exists():
        return 0

    now = time.time()
    cleaned = 0

    for session_dir in TEMP_CHUNK_DIR.iterdir():
        if not session_dir.is_dir():
            continue

        meta_path = session_dir / ".meta.json"
        completed_path = session_dir / ".completed.json"
        if not meta_path.exists():
            # .completed.json 是 /complete 重试幂等返回所依赖的完成记录，
            # 按完成时间保留一个过期窗口，不能作为孤儿目录立即删除。
            if completed_path.exists():
                try:
                    if now - completed_path.stat().st_mtime > CHUNK_UPLOAD_EXPIRY_SECONDS:
                        shutil.rmtree(session_dir, ignore_errors=True)
                        cleaned += 1
                except OSError:
                    shutil.rmtree(session_dir, ignore_errors=True)
                    cleaned += 1
                continue
            # 无 meta 文件的孤儿目录，直接清理
            shutil.rmtree(session_dir, ignore_errors=True)
            cleaned += 1
            continue

        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            created_at = meta.get("created_at", 0)
            if now - created_at > CHUNK_UPLOAD_EXPIRY_SECONDS:
                shutil.rmtree(session_dir, ignore_errors=True)
                cleaned += 1
        except (json.JSONDecodeError, OSError):
            # meta 文件损坏或读取失败，清理该目录
            shutil.rmtree(session_dir, ignore_errors=True)
            cleaned += 1

    return cleaned
