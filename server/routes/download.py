"""
文件下载 API 路由
支持完整下载、分块下载（Range 请求）、批量下载（ZIP 打包）
"""

import io
import os
import re
import zipfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse

from core.config import DOWNLOAD_CHUNK_SIZE
from core.filesystem import _safe_path

router = APIRouter(prefix="/api/download", tags=["文件下载"])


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


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """解析单一 ``bytes`` 范围，返回闭区间 (start, end)。

    按 RFC 9110 处理 ``bytes=start-end``、``bytes=start-``、``bytes=-suffix``：
    end 超出文件末尾时截断到 file_size-1，后缀范围取末尾 N 字节。
    多范围或其它单位返回 None，表示忽略 Range、回退到完整下载。
    范围不可满足时抛 416 并带上 Content-Range。
    """
    def unsatisfiable() -> HTTPException:
        return HTTPException(
            status_code=416,
            detail="请求范围无效",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        return None
    if file_size == 0:
        raise unsatisfiable()
    first, last = match.group(1), match.group(2)
    if first:
        start = int(first)
        if start >= file_size:
            raise unsatisfiable()
        # end 大于文件末尾时应截断，而不是判为无效范围
        end = min(int(last), file_size - 1) if last else file_size - 1
    else:
        suffix = int(last)
        if suffix <= 0:
            raise unsatisfiable()
        start = max(0, file_size - suffix)
        end = file_size - 1
    if start > end:
        raise unsatisfiable()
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
        range_spec = _parse_byte_range(range_header, file_size) if range_header else None
        if range_spec is not None:
            start, end = range_spec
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

        # 在内存中创建 ZIP
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in files_to_add:
                if file_path.is_file():
                    zf.write(file_path, file_path.name)
                elif file_path.is_dir():
                    for root, _dirs, files in os.walk(file_path):
                        for file in files:
                            if file.startswith("."):
                                continue
                            full_path = Path(root) / file
                            arc_name = full_path.relative_to(file_path.parent)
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
