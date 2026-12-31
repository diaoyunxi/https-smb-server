"""
文件下载 API 路由
支持完整下载、分块下载（Range 请求）、批量下载（ZIP 打包）
"""

import io
import os
import zipfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse

from core.config import DOWNLOAD_CHUNK_SIZE
from core.filesystem import _safe_path

router = APIRouter(prefix="/api/download", tags=["文件下载"])

# ZIP 在内存中构建，paths=/ 会把整个存储根目录读进内存 (CWE-400)。
# 与简单上传的 MAX_UPLOAD_SIZE、搜索的 max_results 一致，打包前先做总量校验。
MAX_BATCH_ZIP_FILES = 1000
MAX_BATCH_ZIP_BYTES = 500 * 1024 * 1024


def _get_download_headers(file_path: Path, file_name: str) -> dict:
    """
    构建下载响应头

    :param file_path: 文件路径
    :param file_name: 显示的文件名
    :return: 响应头字典
    """
    import urllib.parse

    encoded_name = urllib.parse.quote(file_name)
    return {
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
        "Content-Type": "application/octet-stream",
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
    }


def _parse_range(range_header: str, file_size: int) -> tuple[int, int]:
    """解析单段 Range: bytes=start-end，返回 (start, end)。

    遵循 RFC 7233：last-byte-pos 超出文件末尾时截断到 file_size-1，
    bytes=-N 表示文件末尾 N 字节（suffix range）。
    """
    if not range_header.lower().startswith("bytes="):
        raise ValueError("不支持的 Range 单位")
    spec = range_header[6:].strip()
    if "," in spec or spec.count("-") != 1:
        raise ValueError("Range 格式无效或暂不支持多段范围")
    first, last = spec.split("-")
    if first == "":
        # suffix range: bytes=-N
        if not last.isdigit() or int(last) <= 0:
            raise ValueError("Range 后缀长度无效")
        start = max(0, file_size - int(last))
        if start >= file_size:
            raise ValueError("请求范围无效")
        return start, file_size - 1
    if not first.isdigit() or (last and not last.isdigit()):
        raise ValueError("Range 起止位置无效")
    start = int(first)
    end = int(last) if last else file_size - 1
    if start >= file_size:
        raise ValueError("请求范围无效")
    end = min(end, file_size - 1)  # 超出文件末尾按 RFC 截断，而不是判 416
    if end < start:
        raise ValueError("请求范围无效")
    return start, end


@router.get("/file")
async def api_download_file(
    path: str = Query(..., description="文件相对路径"),
    request: Request = None,
):
    """
    下载文件
    支持 Range 请求（分块下载/断点续传下载）
    """
    try:
        target = _safe_path(path)
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"文件不存在: {path}")
        if not target.is_file():
            raise HTTPException(status_code=400, detail=f"不是文件: {path}")

        file_size = target.stat().st_size
        headers = _get_download_headers(target, target.name)

        # 处理 Range 请求
        range_header = request.headers.get("range") if request else None
        if range_header:
            # 解析 Range: bytes=start-end（含后缀范围与末尾截断）
            try:
                start, end = _parse_range(range_header, file_size)
            except ValueError:
                raise HTTPException(
                    status_code=416,
                    detail="请求范围无效",
                    headers={"Content-Range": f"bytes */{file_size}"},
                ) from None

            content_length = end - start + 1

            def _range_stream():
                """分块流式读取"""
                with open(target, "rb") as f:
                    f.seek(start)
                    remaining = content_length
                    while remaining > 0:
                        chunk = f.read(min(DOWNLOAD_CHUNK_SIZE, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            return StreamingResponse(
                _range_stream(),
                status_code=206,
                headers={
                    **headers,
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(content_length),
                },
            )

        # 完整下载
        return FileResponse(
            str(target),
            filename=target.name,
            headers=headers,
        )

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail="下载请求参数无效") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"下载失败: {str(e)}") from e


@router.get("/batch")
async def api_download_batch(
    paths: str = Query(..., description="要下载的文件路径列表，逗号分隔"),
):
    """
    批量下载文件（打包为 ZIP）
    路径用逗号分隔，例如: paths=/a.txt,/b/c.pdf
    """
    try:
        path_list = [p.strip() for p in paths.split(",") if p.strip()]
        if not path_list:
            raise HTTPException(status_code=400, detail="未指定要下载的文件")

        # 解析所有文件
        files_to_add = []
        for p in path_list:
            target = _safe_path(p)
            if not target.exists():
                raise HTTPException(status_code=404, detail=f"文件不存在: {p}")
            files_to_add.append(target)

        # 先把待归档条目收集齐并校验总量，避免 ZIP 写了一半才发现超限；
        # 目录递归产生的条目同样计入限制。
        entries: list[tuple[Path, Path]] = []
        total_bytes = 0
        for file_path in files_to_add:
            if file_path.is_file():
                candidates = [(file_path, Path(file_path.name))]
            elif file_path.is_dir():
                candidates = []
                for root, _dirs, files in os.walk(file_path):
                    for file in files:
                        if file.startswith("."):
                            continue
                        full_path = Path(root) / file
                        candidates.append((full_path, full_path.relative_to(file_path.parent)))
            else:
                continue
            for full_path, arc_name in candidates:
                entries.append((full_path, arc_name))
                total_bytes += full_path.stat().st_size
                if len(entries) > MAX_BATCH_ZIP_FILES or total_bytes > MAX_BATCH_ZIP_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="批量下载内容过大，请缩小选择范围或分批下载",
                    )

        # 在内存中创建 ZIP
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for full_path, arc_name in entries:
                zf.write(full_path, arc_name)

        zip_buffer.seek(0)
        import time

        zip_name = f"batch_download_{int(time.time())}.zip"

        def _stream_zip():
            """流式输出 ZIP 数据并在完成后释放缓冲区"""
            try:
                while True:
                    chunk = zip_buffer.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                zip_buffer.close()

        return StreamingResponse(
            _stream_zip(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{zip_name}",
                "Content-Length": str(zip_buffer.getbuffer().nbytes),
            },
        )

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail="下载请求参数无效") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"打包下载失败: {str(e)}") from e
