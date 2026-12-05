"""排队式批量任务 FIFO 调度器、状态同步、超时控制、清理与崩溃恢复"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

from app.batch_docker import (
    ensure_batch_image,
    finalize_batch_container,
    inspect_batch_container,
    resolve_execution_workspace_root,
    start_batch_container,
    stop_batch_container,
)
from app.batch_job_service import emit_batch_job_notification
from app.config import NODE_ID, NODE_NAME, NODE_ROLE
from app.database_models import BatchJobModel, ComputeNodeModel, UserModel
from app.gpu_mode_service import (
    ACTIVE_BATCH_STATUSES,
    GPU_MODE_QUEUED_BATCH,
    get_node_gpu_modes,
    parse_gpu_id_list,
)
from app.node_service import get_node, inventory_for_node, local_inventory
from app.quota_service import check_user_can_provision
from app.remote_agent import RemoteAgentClient, RemoteAgentError
from app.settings_service import load_settings
from app.worker_share import worker_gpu_lock

logger = logging.getLogger(__name__)
MAX_START_RETRIES = 3
TIMEOUT_ERROR_PREFIX = "任务超过最长运行时间"


def _job_spec_payload(job: BatchJobModel, node_id: str, gpu_ids: list[int]) -> dict[str, Any]:
    try:
        env_vars = json.loads(job.env_vars_json or "{}")
    except (TypeError, ValueError):
        env_vars = {}
    try:
        extract_paths = json.loads(job.extract_paths_json or "[]")
    except (TypeError, ValueError):
        extract_paths = []
    return {
        "job_id": job.id,
        "job_uid": job.job_uid,
        "name": job.name,
        "username": job.username,
        "node_id": node_id,
        "gpu_ids": sorted(gpu_ids),
        "mem_limit_gb": job.mem_limit_gb,
        "image": job.image,
        "conda_env": job.conda_env,
        "setup_commands": job.setup_commands,
        "script_mode": job.script_mode,
        "script_path": job.script_path,
        "inline_script": job.inline_script,
        "working_dir": job.working_dir or "",
        "env_vars": env_vars,
        "output_dir": job.output_dir,
        "extract_paths": extract_paths,
        "container_name": job.container_name or f"labbatch-{job.username}-{job.job_uid}",
    }


def _job_manifest_meta(job: BatchJobModel, final_status: str) -> dict[str, Any]:
    return {
        "job_id": job.id,
        "job_uid": job.job_uid,
        "name": job.name,
        "username": job.username,
        "node_id": job.assigned_node_id,
        "node_name": job.assigned_node_name,
        "gpu_ids": parse_gpu_id_list(job.assigned_gpu_ids),
        "image": job.image,
        "script_mode": job.script_mode,
        "script_path": job.script_path,
        "working_dir": job.working_dir or "",
        "output_dir": job.output_dir,
        "status": final_status,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


def _is_remote(node_id: str | None) -> bool:
    return bool(node_id and node_id != NODE_ID)


def _node_client(db, node_id: str) -> RemoteAgentClient | None:
    node = get_node(db, node_id)
    if not node or not node.base_url or not node.agent_token:
        return None
    return RemoteAgentClient(node.base_url, node.agent_token)


def _finalize_job(db, job: BatchJobModel, *, force_stop: bool = False, forced_status: str | None = None) -> None:
    """在锁外执行较慢的容器停止/清理/远端 Agent 调用，仅在最终 DB 状态落库时持有 worker_gpu_lock。"""
    node_id = job.assigned_node_id or NODE_ID
    was_timed_out = forced_status == "timed_out" or str(job.error_message or "").startswith(TIMEOUT_ERROR_PREFIX)
    provisional_status = "cancelled" if job.cancel_requested_at else ("timed_out" if was_timed_out else "failed")
    meta = _job_manifest_meta(job, provisional_status)

    try:
        if _is_remote(node_id):
            client = _node_client(db, node_id)
            if not client:
                logger.warning("任务 %s 无法获取远端节点 %s 客户端，下轮重试清理", job.job_uid, node_id)
                return
            result = client.finalize_batch_job(job.job_uid, {
                "username": job.username,
                "output_dir": job.output_dir,
                "container_id": job.container_id,
                "force_stop": force_stop,
                "job_meta": meta,
            })
        else:
            ws_root = resolve_execution_workspace_root(job.username, use_master_namespace=False)
            result = finalize_batch_container(ws_root, meta, container_id=job.container_id, force_stop=force_stop)
    except (RemoteAgentError, RuntimeError, ValueError) as exc:
        logger.warning("任务 %s 清理/收尾失败，将保留 finalizing 下轮重试: %s", job.job_uid, exc)
        return

    if not result.get("cleaned"):
        logger.warning("任务 %s 容器尚未确认清理完成，保留 finalizing 下轮重试", job.job_uid)
        return

    exit_code = result.get("exit_code")
    oom_killed = bool(result.get("oom_killed", False))
    summary = result.get("result_summary")

    with worker_gpu_lock:
        db.refresh(job)
        if job.cancel_requested_at:
            final_status = "cancelled"
        elif was_timed_out:
            final_status = "timed_out"
        elif exit_code == 0 and not oom_killed:
            final_status = "succeeded"
        else:
            final_status = "failed"
            if oom_killed and not job.error_message:
                job.error_message = "容器因内存超限（OOMKilled）被终止"

        job.exit_code = exit_code
        job.oom_killed = oom_killed
        job.container_cleaned = True
        job.container_id = None
        job.result_summary_json = json.dumps(summary, ensure_ascii=False) if summary is not None else job.result_summary_json
        job.finished_at = datetime.now()
        job.status = final_status
        rewarded_gpu_hours = 0
        if final_status == "succeeded":
            from app.gpu_hours_service import maybe_award_batch_job_gpu_hours
            rewarded_gpu_hours = maybe_award_batch_job_gpu_hours(db, job, now=job.finished_at)
        emit_batch_job_notification(db, job, rewarded_gpu_hours=rewarded_gpu_hours)
        db.commit()


def _reconcile_active_jobs(db) -> None:
    active_jobs = db.query(BatchJobModel).filter(
        BatchJobModel.status.in_(ACTIVE_BATCH_STATUSES),
    ).order_by(BatchJobModel.id.asc()).all()
    now = datetime.now()

    for job in active_jobs:
        node_id = job.assigned_node_id or NODE_ID
        if job.status == "finalizing":
            # 仅沿用持久化到 error_message 的超时标记，避免已成功退出但收尾重试的任务被误判为 timed_out
            is_timeout = str(job.error_message or "").startswith(TIMEOUT_ERROR_PREFIX) and not job.cancel_requested_at
            _finalize_job(db, job, force_stop=True, forced_status="timed_out" if is_timeout else None)
            continue

        # 锁外查询容器实时状态
        try:
            if _is_remote(node_id):
                client = _node_client(db, node_id)
                if not client:
                    continue
                status_info = client.batch_job_status(job.job_uid, job.container_id)
            else:
                status_info = inspect_batch_container(job.job_uid, job.container_id)
        except (RemoteAgentError, RuntimeError) as exc:
            logger.warning("查询任务 %s 状态失败: %s", job.job_uid, exc)
            continue

        exists = bool(status_info.get("exists"))
        running = bool(status_info.get("running"))

        if job.status == "starting":
            if exists:
                with worker_gpu_lock:
                    db.refresh(job)
                    job.container_id = status_info.get("container_id") or job.container_id
                    if running and not job.cancel_requested_at:
                        job.status = "running"
                        job.started_at = job.started_at or now
                        db.commit()
                    else:
                        job.status = "finalizing"
                        db.commit()
                if job.status == "finalizing":
                    _finalize_job(db, job, force_stop=bool(job.cancel_requested_at))
            elif job.started_at and (now - job.started_at) > timedelta(seconds=60):
                with worker_gpu_lock:
                    db.refresh(job)
                    job.status = "failed"
                    job.error_message = job.error_message or "容器启动超时或未能创建"
                    job.container_cleaned = True
                    job.finished_at = now
                    emit_batch_job_notification(db, job)
                    db.commit()
            continue

        # status == "running"
        if job.cancel_requested_at:
            with worker_gpu_lock:
                db.refresh(job)
                job.status = "finalizing"
                db.commit()
            _finalize_job(db, job, force_stop=True, forced_status="cancelled")
            continue

        timed_out = bool(job.started_at and (now - job.started_at).total_seconds() >= job.timeout_seconds)
        if timed_out:
            with worker_gpu_lock:
                db.refresh(job)
                job.status = "finalizing"
                job.error_message = f"{TIMEOUT_ERROR_PREFIX}（{job.timeout_seconds // 60} 分钟）被自动停止"
                db.commit()
            _finalize_job(db, job, force_stop=True, forced_status="timed_out")
            continue

        if not exists or not running:
            with worker_gpu_lock:
                db.refresh(job)
                job.status = "finalizing"
                db.commit()
            _finalize_job(db, job, force_stop=False)


def _node_free_batch_gpus(db, node: ComputeNodeModel, inventory: dict, db_reserved: dict[str, set[int]]) -> tuple[list[int], int]:
    """返回 (当前空闲且可调度的 queued_batch GPU 升序列表, 节点配置的 queued_batch GPU 总数)。"""
    modes = get_node_gpu_modes(db, node.id)
    present_gpus = sorted({int(g["index"]) for g in inventory.get("gpus", []) if isinstance(g, dict) and "index" in g})
    configured_batch = [g for g in present_gpus if modes.get(g) == GPU_MODE_QUEUED_BATCH]

    occupied_runtime: set[int] = set()
    for row in inventory.get("containers", []):
        if row.get("status") in {"running", "merging", "created", "restarting", "paused"} or str(row.get("name") or "").endswith("-merge-old"):
            occupied_runtime.update(parse_gpu_id_list(row.get("gpu_ids")))

    reserved = db_reserved.get(node.id, set())
    free = [g for g in configured_batch if g not in occupied_runtime and g not in reserved]
    return free, len(configured_batch)


def _collect_schedulable_nodes(db) -> list[tuple[ComputeNodeModel, dict]]:
    if NODE_ROLE == "master":
        nodes = db.query(ComputeNodeModel).filter(
            ComputeNodeModel.enabled.is_(True),
            ComputeNodeModel.schedulable.is_(True),
        ).order_by(ComputeNodeModel.id).all()
        result = []
        for node in nodes:
            try:
                inv = inventory_for_node(db, node)
                result.append((node, inv))
            except (RemoteAgentError, RuntimeError, ValueError):
                continue
        return result
    node = get_node(db, NODE_ID)
    if node is None:
        node = ComputeNodeModel(id=NODE_ID, name=NODE_NAME, enabled=True, schedulable=True)
    if not node.enabled or not node.schedulable:
        return []
    try:
        return [(node, local_inventory(db))]
    except RuntimeError:
        return []


def _dispatch_queued_jobs(db) -> None:
    # 锁外采集在线节点与快照，避免持锁阻塞集群 API
    schedulable_nodes = _collect_schedulable_nodes(db)
    if not schedulable_nodes:
        return

    reservations: list[tuple[int, ComputeNodeModel, list[int]]] = []

    # 1. 短暂持有 worker_gpu_lock 完成严格 FIFO 匹配与 DB 占位（status="starting"）
    with worker_gpu_lock:
        queued = db.query(BatchJobModel).filter(
            BatchJobModel.status == "queued",
        ).order_by(BatchJobModel.created_at.asc(), BatchJobModel.id.asc()).all()
        if not queued:
            return

        settings = load_settings(db)
        active = db.query(BatchJobModel).filter(
            BatchJobModel.status.in_(ACTIVE_BATCH_STATUSES),
        ).all()

        running_per_user: dict[int, int] = {}
        db_reserved: dict[str, set[int]] = {}
        for row in active:
            running_per_user[row.user_id] = running_per_user.get(row.user_id, 0) + 1
            if row.assigned_node_id:
                db_reserved.setdefault(row.assigned_node_id, set()).update(parse_gpu_id_list(row.assigned_gpu_ids))

        node_by_id: dict[str, ComputeNodeModel] = {}
        free_by_node: dict[str, list[int]] = {}
        total_batch_by_node: dict[str, int] = {}
        for node, inv in schedulable_nodes:
            node_by_id[node.id] = node
            free_list, total_batch = _node_free_batch_gpus(db, node, inv, db_reserved)
            free_by_node[node.id] = free_list
            total_batch_by_node[node.id] = total_batch

        blocked_nodes: set[str] = set()

        for job in queued:
            if running_per_user.get(job.user_id, 0) >= settings.batch_max_running_jobs_per_user:
                continue

            user = db.query(UserModel).filter(UserModel.id == job.user_id).first()
            if not user:
                job.status = "failed"
                job.error_message = "提交用户不存在"
                job.container_cleaned = True
                job.finished_at = datetime.now()
                db.commit()
                continue
            quota = check_user_can_provision(db, user, commit=False)
            if not quota.allowed:
                if quota.scan_complete:
                    job.status = "failed"
                    job.error_message = "工作区磁盘配额已超限，任务未启动"
                    job.container_cleaned = True
                    job.finished_at = datetime.now()
                    emit_batch_job_notification(db, job)
                    db.commit()
                continue

            chosen_node: ComputeNodeModel | None = None
            if job.placement_mode in ("local", "specific"):
                target_id = job.requested_node_id or NODE_ID
                if target_id not in node_by_id or target_id in blocked_nodes:
                    continue
                if len(free_by_node[target_id]) >= job.gpu_count:
                    chosen_node = node_by_id[target_id]
                elif total_batch_by_node.get(target_id, 0) >= job.gpu_count:
                    blocked_nodes.add(target_id)
                    continue
                else:
                    continue
            else:
                fitting = [
                    nid for nid, free_list in free_by_node.items()
                    if nid not in blocked_nodes and len(free_list) >= job.gpu_count
                ]
                if fitting:
                    fitting.sort(key=lambda nid: (len(free_by_node[nid]) - job.gpu_count, nid))
                    chosen_node = node_by_id[fitting[0]]
                else:
                    # 仅锁定具备 >= job.gpu_count 队列卡的节点以防止饥饿，不阻塞卡数不足的其它小节点
                    for nid, total in total_batch_by_node.items():
                        if total >= job.gpu_count:
                            blocked_nodes.add(nid)
                    continue

            if chosen_node is None:
                continue

            assigned_gpus = sorted(free_by_node[chosen_node.id][:job.gpu_count])
            now = datetime.now()
            job.status = "starting"
            job.assigned_node_id = chosen_node.id
            job.assigned_node_name = chosen_node.name
            job.assigned_gpu_ids = ",".join(map(str, assigned_gpus))
            job.started_at = now
            job.container_name = job.container_name or f"labbatch-{job.username}-{job.job_uid}"
            db.commit()

            free_by_node[chosen_node.id] = [g for g in free_by_node[chosen_node.id] if g not in set(assigned_gpus)]
            running_per_user[job.user_id] = running_per_user.get(job.user_id, 0) + 1
            reservations.append((job.id, chosen_node, assigned_gpus))

    # 2. 在锁外拉取镜像并启动容器（防止长耗时拉取或远端 RPC 冻结全局 API）
    for job_id, chosen_node, assigned_gpus in reservations:
        job = db.query(BatchJobModel).filter(BatchJobModel.id == job_id).first()
        if not job or job.status != "starting":
            continue
        if job.cancel_requested_at:
            with worker_gpu_lock:
                db.refresh(job)
                job.status = "cancelled"
                job.container_cleaned = True
                job.finished_at = datetime.now()
                emit_batch_job_notification(db, job)
                db.commit()
            continue

        spec = _job_spec_payload(job, chosen_node.id, assigned_gpus)
        try:
            if chosen_node.id == NODE_ID:
                ws_root = resolve_execution_workspace_root(job.username, use_master_namespace=False)
                launched = start_batch_container(ws_root, spec)
            else:
                launched = RemoteAgentClient(chosen_node.base_url, chosen_node.agent_token).start_batch_job(spec)

            cancelled_mid_launch = False
            with worker_gpu_lock:
                db.refresh(job)
                job.container_id = launched.get("container_id")
                job.container_name = launched.get("container_name") or job.container_name
                if job.cancel_requested_at:
                    job.status = "finalizing"
                    cancelled_mid_launch = True
                else:
                    job.status = "running"
                db.commit()
            if cancelled_mid_launch:
                _finalize_job(db, job, force_stop=True, forced_status="cancelled")
        except (ValueError, RuntimeError, RemoteAgentError) as exc:
            logger.warning("任务 %s 在节点 %s 启动失败: %s", job.job_uid, chosen_node.id, exc)
            cleaned = False
            try:
                if chosen_node.id == NODE_ID:
                    stop_batch_container(job.job_uid, job.container_id)
                    ws_root = resolve_execution_workspace_root(job.username, use_master_namespace=False)
                    fin = finalize_batch_container(ws_root, _job_manifest_meta(job, "failed"), container_id=job.container_id, force_stop=True)
                    cleaned = bool(fin.get("cleaned"))
                else:
                    fin = RemoteAgentClient(chosen_node.base_url, chosen_node.agent_token).finalize_batch_job(job.job_uid, {
                        "username": job.username,
                        "output_dir": job.output_dir,
                        "container_id": job.container_id,
                        "force_stop": True,
                        "job_meta": _job_manifest_meta(job, "failed"),
                    })
                    cleaned = bool(fin.get("cleaned"))
            except Exception:
                cleaned = False

            with worker_gpu_lock:
                db.refresh(job)
                is_permanent = isinstance(exc, ValueError)
                job.retry_count = int(job.retry_count or 0) + 1
                if not cleaned:
                    # 无法确认远端/本地容器已清理时，保留 GPU 占位进入 finalizing 由下轮调和，杜绝双重调度与孤儿容器
                    job.status = "finalizing"
                    job.error_message = f"启动异常且清理未确认，等待调和: {exc}"
                elif is_permanent or job.retry_count >= MAX_START_RETRIES:
                    job.status = "failed"
                    job.error_message = str(exc)
                    job.container_cleaned = True
                    job.container_id = None
                    job.finished_at = datetime.now()
                    emit_batch_job_notification(db, job)
                else:
                    job.status = "queued"
                    job.assigned_node_id = None
                    job.assigned_node_name = None
                    job.assigned_gpu_ids = ""
                    job.started_at = None
                    job.container_id = None
                    job.error_message = f"上次启动重试失败({job.retry_count}/{MAX_START_RETRIES}): {exc}"
                db.commit()


def tick_batch_jobs(db) -> None:
    """执行一次完整的排队任务调度与状态回收周期（支持 standalone/master/worker 本机队列）。"""
    if NODE_ROLE not in {"standalone", "master", "worker"}:
        return
    _reconcile_active_jobs(db)
    _dispatch_queued_jobs(db)


def recover_batch_jobs(db) -> None:
    """服务启动时恢复中断在 starting/finalizing 状态的批量任务。"""
    if NODE_ROLE not in {"standalone", "master", "worker"}:
        return
    _reconcile_active_jobs(db)
