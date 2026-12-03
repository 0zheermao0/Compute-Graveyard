"""工作区安全路径校验与受控归档下载工具（防穿越、防符号链接逃逸）"""
from __future__ import annotations

import os
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.config import BATCH_DOWNLOAD_MAX_BYTES


def normalize_relative_subpath(subpath: str, *, allow_empty: bool = False) -> str:
    raw = str(subpath or "").strip()
    if not raw:
        if allow_empty:
            return ""
        raise ValueError("路径不能为空")
    if "\x00" in raw or "\r" in raw or "\n" in raw or "\\" in raw:
        raise ValueError("路径包含非法字符")
    if raw.startswith("/"):
        raise ValueError("必须填写相对于工作区的路径，不能以 / 开头")
    parts = [part for part in PurePosixPath(raw).parts if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise ValueError("路径不允许包含 ..")
    normalized = "/".join(parts)
    if not normalized and not allow_empty:
        raise ValueError("路径不能指向工作区根目录")
    return normalized


def resolve_safe_path(root: Path, subpath: str, *, allow_root: bool = True) -> Path:
    """在 root 目录下解析相对路径，拒绝越界与任意层级符号链接。"""
    normalized = normalize_relative_subpath(subpath, allow_empty=allow_root)
    try:
        if root.is_symlink():
            raise ValueError("工作区根目录为非法符号链接")
        root_resolved = root.resolve()
        current = root
        rel = Path(normalized) if normalized else Path()
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("路径包含非法符号链接")
        full = current.resolve()
        full.relative_to(root_resolved)
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError("路径解析失败") from exc
    return full


def content_disposition_header(filename: str) -> str:
    safe_ascii = "".join(ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"} else "_" for ch in filename) or "download"
    return f"attachment; filename=\"{safe_ascii}\"; filename*=UTF-8''{quote(filename)}"


def _cleanup_temp_file(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def build_tar_gz_response(target_dir: Path, archive_name: str, max_bytes: int = BATCH_DOWNLOAD_MAX_BYTES) -> FileResponse:
    """将安全目录打包为临时 .tar.gz（跳过符号链接，限制总字节数）并在响应完成后删除临时文件。"""
    if not target_dir.exists() or not target_dir.is_dir() or target_dir.is_symlink():
        raise HTTPException(status_code=404, detail="目标目录不存在")
    root_resolved = target_dir.resolve()
    total_bytes = 0
    fd, tmp_path = tempfile.mkstemp(prefix="cg-download-", suffix=".tar.gz")
    os.close(fd)
    try:
        with tarfile.open(tmp_path, mode="w:gz") as tar:
            for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
                current_dir = Path(dirpath)
                # 过滤符号链接子目录
                safe_dirs = []
                for dname in sorted(dirnames):
                    child = current_dir / dname
                    if not child.is_symlink():
                        safe_dirs.append(dname)
                dirnames[:] = safe_dirs
                for fname in sorted(filenames):
                    fpath = current_dir / fname
                    if fpath.is_symlink() or not fpath.is_file():
                        continue
                    try:
                        resolved_file = fpath.resolve()
                        resolved_file.relative_to(root_resolved)
                        st = resolved_file.stat()
                    except (OSError, ValueError):
                        continue
                    total_bytes += st.st_size
                    if total_bytes > max_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"归档内容超过大小限制（最大 {max_bytes // (1024**2)} MiB），请单独下载子文件",
                        )
                    arcname = str(resolved_file.relative_to(root_resolved)).replace("\\", "/")
                    tar.add(resolved_file, arcname=arcname, recursive=False)
    except BaseException:
        _cleanup_temp_file(tmp_path)
        raise
    return FileResponse(
        tmp_path,
        media_type="application/gzip",
        headers={"Content-Disposition": content_disposition_header(archive_name)},
        background=BackgroundTask(_cleanup_temp_file, tmp_path),
    )


def build_file_or_dir_download_response(root: Path, subpath: str, *, default_archive_name: str = "archive.tar.gz", allow_root: bool = False) -> FileResponse:
    try:
        target = resolve_safe_path(root, subpath, allow_root=allow_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.exists():
        raise HTTPException(status_code=404, detail="目标路径不存在")
    if target.is_file():
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise HTTPException(status_code=404, detail="文件不可读") from exc
        if size > BATCH_DOWNLOAD_MAX_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"文件超过单次下载限制（最大 {BATCH_DOWNLOAD_MAX_BYTES // (1024**2)} MiB），请通过 SFTP/SSH 提取",
            )
        return FileResponse(
            str(target),
            media_type="application/octet-stream",
            headers={"Content-Disposition": content_disposition_header(target.name)},
        )
    if target.is_dir():
        archive_name = f"{target.name}.tar.gz" if subpath.strip() else default_archive_name
        return build_tar_gz_response(target, archive_name)
    raise HTTPException(status_code=400, detail="不支持下载该文件类型")
