"""排队式批量任务用户 API：策略、提交、列表、详情、取消、日志与结果提取下载"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.auth import get_current_user, get_current_user_or_personal
from app.batch_docker import (
    build_batch_download_response,
    list_batch_artifacts,
    read_batch_logs,
    resolve_execution_workspace_root,
)
from app.batch_job_service import (
    TERMINAL_BATCH_STATUSES,
    build_batch_policy_summary,
    queue_positions_map,
    request_cancel_batch_job,
    serialize_batch_job,
    validate_and_create_batch_job,
)
from app.batch_scheduler import tick_batch_jobs
from app.config import NODE_ID, NODE_ROLE
from app.database import get_db
from app.database_models import BatchJobModel
from app.models import BatchJobCreateRequest, BatchJobResponse
from app.node_service import get_node
from app.remote_agent import RemoteAgentClient, RemoteAgentError
from app.workspace_paths import content_disposition_header, normalize_relative_subpath

router = APIRouter()


def _require_batch_capable_role() -> None:
    if NODE_ROLE not in {"standalone", "master"}:
        raise HTTPException(status_code=403, detail="当前节点为 Worker 角色，请在主节点提交和管理排队任务")


def _get_job_or_404(db, job_id: int) -> BatchJobModel:
    job = db.query(BatchJobModel).filter(BatchJobModel.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="排队任务不存在")
    return job


def _require_owner_or_admin(job: BatchJobModel, user) -> None:
    if user.role != "admin" and job.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权访问他人任务详情或结果")


@router.get("/policy")
def get_batch_policy(user=Depends(get_current_user_or_personal), db=Depends(get_db)):
    _require_batch_capable_role()
    return build_batch_policy_summary(db, user)


@router.post("", response_model=BatchJobResponse, status_code=201)
def create_batch_job(
    req: BatchJobCreateRequest,
    user=Depends(get_current_user_or_personal),
    db=Depends(get_db),
):
    _require_batch_capable_role()
    job = validate_and_create_batch_job(db, user, req)
    qmap = queue_positions_map(db)
    return serialize_batch_job(job, queue_positions=qmap)


@router.get("", response_model=list[BatchJobResponse])
def list_batch_jobs(
    scope: str = Query("mine", pattern="^(mine|queue)$"),
    status: Optional[str] = Query(None),
    node_id: Optional[str] = Query(None),
    user=Depends(get_current_user_or_personal),
    db=Depends(get_db),
):
    _require_batch_capable_role()
    query = db.query(BatchJobModel)
    if scope == "mine":
        query = query.filter(BatchJobModel.user_id == user.id)
    else:
        query = query.filter(BatchJobModel.status.in_(["queued", "starting", "running", "finalizing"]))
    if status:
        query = query.filter(BatchJobModel.status == status)
    if node_id:
        query = query.filter(
            (BatchJobModel.assigned_node_id == node_id) | (BatchJobModel.requested_node_id == node_id)
        )

    if scope == "queue":
        rows = query.order_by(BatchJobModel.created_at.asc(), BatchJobModel.id.asc()).limit(200).all()
    else:
        rows = query.order_by(BatchJobModel.created_at.desc(), BatchJobModel.id.desc()).limit(200).all()

    qmap = queue_positions_map(db)
    return [
        serialize_batch_job(
            row,
            queue_positions=qmap,
            redact=(scope == "queue" and user.role != "admin" and row.user_id != user.id),
            viewer_user_id=user.id,
        )
        for row in rows
    ]


@router.get("/{job_id}", response_model=BatchJobResponse)
def get_batch_job(job_id: int, user=Depends(get_current_user_or_personal), db=Depends(get_db)):
    _require_batch_capable_role()
    job = _get_job_or_404(db, job_id)
    _require_owner_or_admin(job, user)
    return serialize_batch_job(job, queue_positions=queue_positions_map(db), viewer_user_id=user.id)


@router.post("/{job_id}/cancel", response_model=BatchJobResponse)
def cancel_batch_job(job_id: int, user=Depends(get_current_user_or_personal), db=Depends(get_db)):
    _require_batch_capable_role()
    job = _get_job_or_404(db, job_id)
    _require_owner_or_admin(job, user)
    actor = "admin" if user.role == "admin" and job.user_id != user.id else "user"
    was_running = job.status in ("starting", "running", "finalizing")
    request_cancel_batch_job(db, job, actor)
    if was_running:
        # 尝试立即同步执行一次收尾清理，避免用户长时间等待下个调度周期
        try:
            tick_batch_jobs(db)
            db.refresh(job)
        except Exception:
            pass
    return serialize_batch_job(job, queue_positions=queue_positions_map(db))


@router.delete("/{job_id}")
def delete_batch_job(job_id: int, user=Depends(get_current_user), db=Depends(get_db)):
    _require_batch_capable_role()
    job = _get_job_or_404(db, job_id)
    _require_owner_or_admin(job, user)
    if job.status not in TERMINAL_BATCH_STATUSES:
        raise HTTPException(status_code=400, detail="请先取消正在排队或运行中的任务，再删除记录")
    db.delete(job)
    db.commit()
    return {"message": "任务记录已删除（工作区结果文件已保留）"}


@router.get("/{job_id}/logs")
def get_batch_job_logs(
    job_id: int,
    tail: int = Query(300, ge=10, le=5000),
    user=Depends(get_current_user_or_personal),
    db=Depends(get_db),
):
    _require_batch_capable_role()
    job = _get_job_or_404(db, job_id)
    _require_owner_or_admin(job, user)
    if not job.assigned_node_id:
        return {"content": "", "truncated": False, "size_bytes": 0}
    node_id = job.assigned_node_id
    if node_id == NODE_ID:
        ws_root = resolve_execution_workspace_root(job.username, use_master_namespace=False)
        try:
            return read_batch_logs(ws_root, job.output_dir, tail=tail)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    node = get_node(db, node_id)
    if not node:
        raise HTTPException(status_code=404, detail="执行节点不存在")
    try:
        return RemoteAgentClient(node.base_url, node.agent_token).batch_job_logs(
            job.job_uid, job.username, job.output_dir, tail=tail
        )
    except RemoteAgentError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/{job_id}/artifacts")
def get_batch_job_artifacts(
    job_id: int,
    path: str = Query("", description="artifacts 目录下的相对子路径"),
    user=Depends(get_current_user_or_personal),
    db=Depends(get_db),
):
    _require_batch_capable_role()
    job = _get_job_or_404(db, job_id)
    _require_owner_or_admin(job, user)
    if not job.assigned_node_id:
        return {"path": path or "", "items": []}
    node_id = job.assigned_node_id
    if node_id == NODE_ID:
        ws_root = resolve_execution_workspace_root(job.username, use_master_namespace=False)
        try:
            return list_batch_artifacts(ws_root, job.output_dir, subpath=path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    node = get_node(db, node_id)
    if not node:
        raise HTTPException(status_code=404, detail="执行节点不存在")
    try:
        return RemoteAgentClient(node.base_url, node.agent_token).batch_job_artifacts(
            job.job_uid, job.username, job.output_dir, subpath=path
        )
    except RemoteAgentError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/{job_id}/download")
def download_batch_job_artifact(
    job_id: int,
    path: str = Query("", description="相对 artifacts 的文件路径，留空则打包全部结果"),
    user=Depends(get_current_user_or_personal),
    db=Depends(get_db),
):
    _require_batch_capable_role()
    job = _get_job_or_404(db, job_id)
    _require_owner_or_admin(job, user)
    if not job.assigned_node_id:
        raise HTTPException(status_code=404, detail="任务尚未开始，暂无可下载结果")
    try:
        clean_path = normalize_relative_subpath(path, allow_empty=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    node_id = job.assigned_node_id
    if node_id == NODE_ID:
        ws_root = resolve_execution_workspace_root(job.username, use_master_namespace=False)
        try:
            return build_batch_download_response(ws_root, job.output_dir, subpath=clean_path, job_uid=job.job_uid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    node = get_node(db, node_id)
    if not node:
        raise HTTPException(status_code=404, detail="执行节点不存在")
    try:
        chunks, media_type, _ = RemoteAgentClient(node.base_url, node.agent_token).stream_batch_job_download(
            job.job_uid, job.username, job.output_dir, subpath=clean_path
        )
    except RemoteAgentError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    filename = clean_path.split("/")[-1] if clean_path else f"{job.job_uid}-artifacts.tar.gz"
    if media_type == "application/gzip" and not filename.endswith(".tar.gz"):
        filename = f"{filename}.tar.gz"
    return StreamingResponse(
        chunks,
        media_type=media_type,
        headers={"Content-Disposition": content_disposition_header(filename)},
    )
