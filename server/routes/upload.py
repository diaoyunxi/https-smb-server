"""
文件上传 API 路由
支持简单上传和分块上传（断点续传）
"""

from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from core.config import CHUNK_SIZE, MAX_UPLOAD_SIZE
from core.filesystem import (
    cancel_chunk_upload,
    complete_chunk_upload,
    get_upload_status,
    init_chunk_upload,
    simple_upload,
    upload_chunk,
)

router = APIRouter(prefix="/api/upload", tags=["文件上传"])

# 流式读取块大小：边读边校验限额，避免一次性把超大 body 缓冲进内存
_READ_CHUNK = 1024 * 1024


async def _read_limited(file: UploadFile) -> bytes:
    """流式读取简单上传内容，超过配置上限立即中止，不缓冲无界数据。"""
    return await _read_limited_with_limit(file, MAX_UPLOAD_SIZE)


async def _read_limited_with_limit(file: UploadFile, limit: int | None) -> bytes:
    """流式读取上传内容，最多缓冲 limit 字节；limit 为 None 表示不限制。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        # 最多再读「剩余额度 + 1」字节：一旦超限立即判定，不缓冲超限块
        next_size = _READ_CHUNK if limit is None else min(_READ_CHUNK, limit - total + 1)
        piece = await file.read(next_size)
        if not piece:
            break
        total += len(piece)
        if limit is not None and total > limit:
            raise HTTPException(status_code=413, detail=f"文件大小超过限制 ({limit} 字节)")
        chunks.append(piece)
    return b"".join(chunks)


# =====================================================================
# 请求模型
# =====================================================================


class InitUploadRequest(BaseModel):
    """初始化分块上传请求"""

    path: str = Field(default="", description="目标目录相对路径")
    file_name: str = Field(..., min_length=1, max_length=255, description="文件名")
    file_size: int = Field(..., gt=0, description="文件总大小（字节）")
    file_hash: str = Field(default="", description="文件完整MD5，用于秒传判断")


class CompleteUploadRequest(BaseModel):
    """完成分块上传请求"""

    upload_id: str = Field(..., description="上传会话ID")


class CancelUploadRequest(BaseModel):
    """取消分块上传请求"""

    upload_id: str = Field(..., description="上传会话ID")


# =====================================================================
# 简单上传（小文件，非分块）
# =====================================================================


@router.post("/simple")
async def api_simple_upload(
    path: str = Form(default="", description="目标目录相对路径"),
    file: Annotated[UploadFile, File(description="上传的文件")] = ...,
    overwrite: bool = Form(default=False, description="是否覆盖已存在文件"),
):
    """
    简单文件上传（适合小文件，单次请求完成）
    """
    try:
        # 边读边校验文件大小，超限立即返回 413，不把整个请求体缓冲进内存
        content = await _read_limited(file)
        info = simple_upload(path, file.filename or "unnamed", content, overwrite)
        return {"success": True, "data": info}
    except HTTPException:
        # 上面主动抛出的 413 不能被兜底分支转成 500
        raise
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail="文件冲突，请检查后重试") from e
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="文件不存在或路径无效") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail="上传请求无效") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"上传失败: {str(e)}") from e


# =====================================================================
# 分块上传（大文件，支持断点续传）
# =====================================================================


@router.post("/init")
async def api_init_upload(req: InitUploadRequest):
    """
    初始化分块上传会话

    返回 upload_id，后续用此ID上传各分块。
    如果文件已存在且MD5匹配，自动秒传。
    """
    try:
        total_chunks = (req.file_size + CHUNK_SIZE - 1) // CHUNK_SIZE
        result = init_chunk_upload(
            req.path,
            req.file_name,
            req.file_size,
            total_chunks,
            req.file_hash,
        )
        return {"success": True, "data": result}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="文件不存在或路径无效") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail="上传请求无效") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"初始化失败: {str(e)}") from e


@router.put("/chunk/{upload_id}/{chunk_index}")
async def api_upload_chunk(
    upload_id: str,
    chunk_index: int,
    chunk: Annotated[UploadFile, File(description="分块数据")] = ...,
):
    """
    上传单个分块

    :param upload_id: 上传会话ID（由 /init 返回）
    :param chunk_index: 分块索引（从0开始）
    """
    try:
        # 与简单上传一致：边读边按分块大小限额，避免超大请求体先被完整缓冲进内存
        data = await _read_limited_with_limit(chunk, CHUNK_SIZE)
        result = upload_chunk(upload_id, chunk_index, data)
        return {"success": True, "data": result}
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="文件不存在或路径无效") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail="上传请求无效") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"分块上传失败: {str(e)}") from e


@router.post("/complete")
async def api_complete_upload(req: CompleteUploadRequest):
    """
    完成分块上传，合并所有分块为完整文件
    """
    try:
        result = complete_chunk_upload(req.upload_id)
        return {"success": True, "data": result}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="文件不存在或路径无效") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail="上传请求无效") from e
    except OSError as e:
        raise HTTPException(status_code=400, detail="上传请求无效") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"合并失败: {str(e)}") from e


@router.post("/cancel")
async def api_cancel_upload(req: CancelUploadRequest):
    """
    取消分块上传，清理临时文件
    """
    try:
        result = cancel_chunk_upload(req.upload_id)
        return {"success": True, "data": result}
    except ValueError as e:
        raise HTTPException(status_code=400, detail="非法的上传会话 ID") from e
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="上传会话不存在") from e
    except Exception as exc:
        raise HTTPException(status_code=500, detail="取消上传失败") from exc


@router.get("/status/{upload_id}")
async def api_upload_status(upload_id: str):
    """
    查询分块上传进度
    """
    try:
        result = get_upload_status(upload_id)
        return {"success": True, "data": result}
    except ValueError as e:
        raise HTTPException(status_code=400, detail="非法的上传会话 ID") from e
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail="文件不存在或路径无效") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail="服务器内部错误") from e
