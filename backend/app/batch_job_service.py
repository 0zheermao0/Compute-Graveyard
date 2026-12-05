"""排队式批量任务校验、提交、队列视图、取消与通知服务"""
from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from app.batch_docker import check_workspace_script_exists, resolve_execution_workspace_root
from app.config import DOCKER_BASE_IMAGE, NODE_ID, NODE_NAME, NODE_ROLE
from app.database_models import BatchJobModel, ComputeNodeModel, UserModel, UserNotificationModel
from app.gpu_mode_service import (
    ACTIVE_BATCH_STATUSES,
    GPU_MODE_QUEUED_BATCH,
    get_node_gpu_modes,
    runtime_batch_gpu_ids,
    runtime_ssh_gpu_ids,
)
from app.models import BatchJobCreateRequest, BatchJobResponse
from app.node_service import aggregate_inventories, get_node, inventory_for_node, local_inventory
from app.quota_service import check_user_can_provision
from app.remote_agent import RemoteAgentClient, RemoteAgentError
from app.settings_service import load_settings, parse_allowed_images
from app.worker_share import worker_gpu_lock
from app.workspace_paths import normalize_relative_subpath

_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
_CONDA_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_FORBIDDEN_ENV_KEYS = {
    "CUDA_VISIBLE_DEVICES",
    "NVIDIA_VISIBLE_DEVICES",
    "LD_PRELOAD",
    "LD_AUDIT",
    "LD_LIBRARY_PATH",
    "BASH_ENV",
    "ENV",
    "PROMPT_COMMAND",
    "IFS",
    "SSH_PASSWORD",
    "DOCKER_HOST",
}
_FORBIDDEN_EXTRACT_PREFIXES = ("/proc", "/sys", "/dev", "/etc", "/var/run", "/output", "/cg_runner", "/cg_logs")
TERMINAL_BATCH_STATUSES = ("succeeded", "failed", "timed_out", "cancelled")
ALL_ACTIVE_BATCH_STATUSES = ("queued", *ACTIVE_BATCH_STATUSES)


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip()).strip("-").lower()
    return (cleaned[:32] or "job")


def _image_allowed(image: str, allowed_raw: str) -> bool:
    if image == DOCKER_BASE_IMAGE:
        return True
    entries = parse_allowed_images(allowed_raw)
    if not entries:
        return False
    for pattern in entries:
        if pattern == "*":
            return True
        if fnmatch.fnmatchcase(image, pattern):
            return True
    return False


def _eligible_nodes_with_inventory(db) -> list[tuple[ComputeNodeModel, dict | None, bool]]:
    if NODE_ROLE == "master":
        nodes = db.query(ComputeNodeModel).filter(
            ComputeNodeModel.enabled.is_(True),
            ComputeNodeModel.schedulable.is_(True),
        ).order_by(ComputeNodeModel.id).all()
        result = []
        for node in nodes:
            try:
                inv = inventory_for_node(db, node)
                result.append((node, inv, True))
            except (RemoteAgentError, RuntimeError, ValueError):
                result.append((node, None, False))
        return result
    node = get_node(db, NODE_ID)
    if node is None:
        node = ComputeNodeModel(id=NODE_ID, name=NODE_NAME, enabled=True, schedulable=True)
    if not node.enabled or not node.schedulable:
        return []
    try:
        return [(node, local_inventory(db), True)]
    except RuntimeError:
        return [(node, None, False)]


def _configured_batch_gpus_on_node(db, node_id: str, inventory: dict | None) -> list[int]:
    modes = get_node_gpu_modes(db, node_id)
    if inventory is not None:
        present = {int(g["index"]) for g in inventory.get("gpus", []) if isinstance(g, dict) and "index" in g}
        return sorted(gid for gid in present if modes.get(gid) == GPU_MODE_QUEUED_BATCH)
    return sorted(gid for gid, mode in modes.items() if mode == GPU_MODE_QUEUED_BATCH)


def build_batch_policy_summary(db, user: UserModel) -> dict[str, Any]:
    settings = load_settings(db)
    allowed_images = parse_allowed_images(settings.batch_allowed_images)
    if DOCKER_BASE_IMAGE not in allowed_images:
        allowed_images = [DOCKER_BASE_IMAGE, *allowed_images]

    my_queued = db.query(BatchJobModel).filter(
        BatchJobModel.user_id == user.id,
        BatchJobModel.status == "queued",
    ).count()
    my_running = db.query(BatchJobModel).filter(
        BatchJobModel.user_id == user.id,
        BatchJobModel.status.in_(ACTIVE_BATCH_STATUSES),
    ).count()

    queued_all = db.query(BatchJobModel).filter(BatchJobModel.status == "queued").all()
    running_all = db.query(BatchJobModel).filter(BatchJobModel.status.in_(ACTIVE_BATCH_STATUSES)).all()

    node_summaries = []
    if NODE_ROLE == "master":
        inv_items = aggregate_inventories(db, enabled_only=True)
    else:
        try:
            inv_items = [{"node": {"id": NODE_ID, "name": NODE_NAME, "schedulable": True, "is_local": True}, "online": True, "inventory": local_inventory(db), "error": None}]
        except RuntimeError:
            inv_items = [{"node": {"id": NODE_ID, "name": NODE_NAME, "schedulable": True, "is_local": True}, "online": False, "inventory": None, "error": "本地节点不可用"}]

    for item in inv_items:
        node_info = item["node"]
        nid = node_info["id"]
        inv = item.get("inventory")
        batch_gpus = _configured_batch_gpus_on_node(db, nid, inv)
        ssh_busy = runtime_ssh_gpu_ids(inv)
        batch_busy = runtime_batch_gpu_ids(inv)
        db_busy = {
            int(g)
            for j in running_all
            if j.assigned_node_id == nid
            for g in str(j.assigned_gpu_ids or "").split(",")
            if g.strip().isdigit()
        }
        draining_gpus = sorted(g for g in batch_gpus if g in ssh_busy)
        busy_batch_gpus = sorted(g for g in batch_gpus if g in (batch_busy | db_busy))
        free_gpus = sorted(g for g in batch_gpus if g not in (ssh_busy | batch_busy | db_busy))
        node_queued = sum(1 for j in queued_all if j.placement_mode == "auto" or j.requested_node_id == nid)
        node_running = sum(1 for j in running_all if j.assigned_node_id == nid)
        node_summaries.append({
            "node_id": nid,
            "node_name": node_info["name"],
            "is_local": bool(node_info.get("is_local", nid == NODE_ID)),
            "online": bool(item["online"]),
            "schedulable": bool(node_info.get("schedulable", True)),
            "batch_gpu_indices": batch_gpus,
            "total_batch_gpus": len(batch_gpus),
            "free_batch_gpus": len(free_gpus),
            "busy_batch_gpus": len(busy_batch_gpus),
            "draining_batch_gpus": len(draining_gpus),
            "queued_count": node_queued if batch_gpus else 0,
            "running_count": node_running,
        })

    return {
        "default_image": DOCKER_BASE_IMAGE,
        "allowed_images": allowed_images,
        "allow_custom_image": "*" in allowed_images or any("*" in item or "?" in item for item in allowed_images),
        "default_timeout_hours": settings.batch_default_timeout_hours,
        "max_timeout_hours": settings.batch_max_timeout_hours,
        "max_queued_jobs_per_user": settings.batch_max_queued_jobs_per_user,
        "max_running_jobs_per_user": settings.batch_max_running_jobs_per_user,
        "mem_gb_per_gpu": settings.batch_mem_gb_per_gpu,
        "user_max_gpus": user.max_gpus_per_user,
        "user_queued_jobs": my_queued,
        "user_running_jobs": my_running,
        "cluster_queued_jobs": len(queued_all),
        "cluster_running_jobs": len(running_all),
        "nodes": node_summaries,
    }


def validate_and_create_batch_job(db, user: UserModel, req: BatchJobCreateRequest) -> BatchJobModel:
    if user.role not in ("user", "admin"):
        raise HTTPException(status_code=403, detail="无权限提交排队任务")
    if user.role != "admin" and not user.approved:
        raise HTTPException(status_code=403, detail="账号尚未通过审批")

    settings = load_settings(db)

    # 1. 磁盘配额检查
    quota = check_user_can_provision(db, user)
    if not quota.allowed:
        detail = "暂时无法确认工作区容量，请稍后重试" if not quota.scan_complete else "工作区已超过磁盘配额，请清理文件后再提交排队任务"
        raise HTTPException(status_code=400, detail=detail)

    # 2. 用户排队数量上限
    my_queued = db.query(BatchJobModel).filter(
        BatchJobModel.user_id == user.id,
        BatchJobModel.status == "queued",
    ).count()
    if my_queued >= settings.batch_max_queued_jobs_per_user:
        raise HTTPException(status_code=400, detail=f"每人最多同时排队 {settings.batch_max_queued_jobs_per_user} 个任务")

    # 3. 基本名称
    name = (req.name or "").strip()
    if not name or len(name) > 120 or "\x00" in name:
        raise HTTPException(status_code=400, detail="任务名称必填且长度不超过 120 字符")

    # 4. 镜像校验
    image = (req.image or "").strip() or DOCKER_BASE_IMAGE
    if not _IMAGE_RE.fullmatch(image):
        raise HTTPException(status_code=400, detail="容器镜像名称格式无效")
    if not _image_allowed(image, settings.batch_allowed_images):
        raise HTTPException(status_code=400, detail=f"镜像 {image} 不在管理员允许的白名单内")

    # 5. Conda / setup / env_vars 校验
    conda_env = (req.conda_env or "").strip() or None
    if conda_env:
        if ".." in conda_env or not _CONDA_RE.fullmatch(conda_env):
            raise HTTPException(status_code=400, detail="Conda 环境名称格式无效")
        if conda_env.startswith("/") and not conda_env.startswith("/workspace/"):
            raise HTTPException(status_code=400, detail="Conda 环境路径仅允许环境名或 /workspace/ 下路径")

    setup_commands = (req.setup_commands or "").strip() or None
    if setup_commands:
        if "\x00" in setup_commands or len(setup_commands.encode("utf-8")) > 16 * 1024:
            raise HTTPException(status_code=400, detail="环境准备命令不能超过 16 KiB 且不能含非法字符")

    env_vars: dict[str, str] = {}
    if len(req.env_vars) > 32:
        raise HTTPException(status_code=400, detail="自定义环境变量最多 32 项")
    for k, v in req.env_vars.items():
        key = str(k).strip()
        val = str(v)
        if not _ENV_KEY_RE.fullmatch(key):
            raise HTTPException(status_code=400, detail=f"环境变量名无效: {key}")
        if key in _FORBIDDEN_ENV_KEYS or key.startswith(("CG_JOB_", "CG_BATCH_", "CG_")):
            raise HTTPException(status_code=400, detail=f"禁止覆盖受保护的环境变量: {key}")
        if "\x00" in val or len(val) > 4096:
            raise HTTPException(status_code=400, detail=f"环境变量 {key} 值过长或包含非法字符")
        env_vars[key] = val

    # 6. 工作目录、运行脚本校验
    try:
        working_dir = normalize_relative_subpath(req.working_dir, allow_empty=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"工作目录非法: {exc}") from exc

    script_mode = req.script_mode
    script_path: str | None = None
    inline_script: str | None = None
    if script_mode == "inline":
        inline_script = (req.inline_script or "").strip()
        if not inline_script:
            raise HTTPException(status_code=400, detail="请填写运行脚本内容")
        if "\x00" in inline_script or len(inline_script.encode("utf-8")) > 128 * 1024:
            raise HTTPException(status_code=400, detail="在线脚本不能超过 128 KiB 且不能包含非法字符")
    else:
        try:
            script_path = normalize_relative_subpath(req.script_path or "", allow_empty=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"工作区脚本路径非法: {exc}") from exc

    # 7. 输出目录与结果提取路径校验
    job_uid = f"bj-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    if req.output_dir and req.output_dir.strip():
        try:
            output_dir = normalize_relative_subpath(req.output_dir, allow_empty=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"结果输出目录非法: {exc}") from exc
        if output_dir.startswith(".ssh"):
            raise HTTPException(status_code=400, detail="结果输出目录不能指向 .ssh")
    else:
        output_dir = f"batch_jobs/{job_uid}-{_slugify(name)}"

    # 禁止同一用户的活跃任务共用或嵌套同一个输出目录，避免日志与清单互相覆盖
    active_user_outputs = [
        row.output_dir
        for row in db.query(BatchJobModel).filter(
            BatchJobModel.user_id == user.id,
            BatchJobModel.status.in_(ALL_ACTIVE_BATCH_STATUSES),
        ).all()
        if row.output_dir
    ]
    for existing_out in active_user_outputs:
        norm_existing = existing_out.strip("/")
        norm_new = output_dir.strip("/")
        if (
            norm_new == norm_existing
            or norm_new.startswith(norm_existing + "/")
            or norm_existing.startswith(norm_new + "/")
        ):
            raise HTTPException(
                status_code=400,
                detail=f"结果输出目录 {output_dir} 与进行中任务的输出目录 {existing_out} 冲突，请更换目录或留空自动生成",
            )

    extract_paths: list[str] = []
    if len(req.extract_paths) > 16:
        raise HTTPException(status_code=400, detail="额外提取路径最多 16 项")
    for raw_path in req.extract_paths:
        item = str(raw_path or "").strip()
        if not item:
            continue
        if "\x00" in item or "\n" in item or "\r" in item or ".." in item.split("/"):
            raise HTTPException(status_code=400, detail=f"提取路径非法: {item}")
        if not item.startswith("/"):
            raise HTTPException(status_code=400, detail=f"额外提取路径必须是容器内非根绝对路径: {item}")
        norm_item = "/" + posixpath.normpath(item).lstrip("/")
        if norm_item == "/":
            raise HTTPException(status_code=400, detail=f"额外提取路径必须是容器内非根绝对路径: {item}")
        if any(norm_item == prefix or norm_item.startswith(prefix + "/") for prefix in _FORBIDDEN_EXTRACT_PREFIXES):
            raise HTTPException(status_code=400, detail=f"提取路径不能指向系统保留目录: {item}")
        extract_paths.append(norm_item)

    # 8. GPU 数量与超时校验
    gpu_count = int(req.gpu_count)
    if gpu_count < 1:
        raise HTTPException(status_code=400, detail="排队任务至少需要 1 块 GPU")
    if user.role != "admin" and gpu_count > user.max_gpus_per_user:
        raise HTTPException(status_code=400, detail=f"单任务 GPU 数量不能超过个人 GPU 配额（{user.max_gpus_per_user} 块）")

    timeout_hours = float(req.timeout_hours) if req.timeout_hours is not None else float(settings.batch_default_timeout_hours)
    timeout_seconds = int(round(timeout_hours * 3600))
    if timeout_seconds < 60:
        raise HTTPException(status_code=400, detail="任务超时时间不能少于 1 分钟")
    if timeout_seconds > settings.batch_max_timeout_hours * 3600:
        raise HTTPException(status_code=400, detail=f"任务超时时间不能超过管理员上限（{settings.batch_max_timeout_hours} 小时）")

    # 9. 节点放置与排队模式 GPU 可满足性检查
    placement_mode = req.placement_mode
    requested_node_id = (req.node_id or "").strip() or None
    if NODE_ROLE != "master":
        placement_mode = "local"
        requested_node_id = NODE_ID
    elif placement_mode == "local":
        requested_node_id = NODE_ID
    elif placement_mode == "specific" and not requested_node_id:
        raise HTTPException(status_code=400, detail="指定节点模式下必须提供 node_id")

    if script_mode == "workspace_path" and placement_mode == "auto":
        raise HTTPException(status_code=400, detail="使用工作区脚本路径时请指定本机或具体目标节点（各节点工作区相互独立）")

    candidates = _eligible_nodes_with_inventory(db)
    if placement_mode in ("local", "specific"):
        matched = [entry for entry in candidates if entry[0].id == requested_node_id]
        if not matched:
            raise HTTPException(status_code=400, detail="目标节点不存在、已禁用或不可调度")
        target_node, target_inv, target_online = matched[0]
        batch_gpus = _configured_batch_gpus_on_node(db, target_node.id, target_inv)
        if len(batch_gpus) < gpu_count:
            raise HTTPException(
                status_code=400,
                detail=f"节点 {target_node.name} 当前仅有 {len(batch_gpus)} 块排队模式 GPU，无法满足 {gpu_count} 卡需求",
            )
        # 校验工作区脚本存在性
        if script_mode == "workspace_path" and script_path:
            if target_node.id == NODE_ID:
                ws_root = resolve_execution_workspace_root(user.username, use_master_namespace=False)
                ok, detail = check_workspace_script_exists(ws_root, script_path)
                if not ok:
                    raise HTTPException(status_code=400, detail=detail)
            else:
                if not target_online:
                    raise HTTPException(status_code=502, detail="目标 Worker 节点离线，无法校验工作区脚本")
                try:
                    check = RemoteAgentClient(target_node.base_url, target_node.agent_token).check_workspace_file(user.username, script_path)
                except RemoteAgentError as exc:
                    raise HTTPException(status_code=502, detail=f"校验 Worker 脚本失败: {exc}") from exc
                if not check.get("exists"):
                    raise HTTPException(status_code=400, detail=check.get("detail") or f"目标节点工作区中不存在脚本: {script_path}")
    else:
        capable = [
            entry for entry in candidates
            if len(_configured_batch_gpus_on_node(db, entry[0].id, entry[1])) >= gpu_count
        ]
        if not capable:
            raise HTTPException(
                status_code=400,
                detail=f"集群中暂无节点配置了至少 {gpu_count} 块排队模式 GPU，请联系管理员调整显卡模式",
            )

    mem_limit_gb = settings.batch_mem_gb_per_gpu * gpu_count
    job = BatchJobModel(
        job_uid=job_uid,
        name=name,
        user_id=user.id,
        username=user.username,
        placement_mode=placement_mode,
        requested_node_id=requested_node_id,
        gpu_count=gpu_count,
        assigned_gpu_ids="",
        mem_limit_gb=mem_limit_gb,
        image=image,
        conda_env=conda_env,
        setup_commands=setup_commands,
        script_mode=script_mode,
        script_path=script_path,
        inline_script=inline_script,
        working_dir=working_dir,
        env_vars_json=json.dumps(env_vars, ensure_ascii=False),
        output_dir=output_dir,
        extract_paths_json=json.dumps(extract_paths, ensure_ascii=False),
        timeout_seconds=timeout_seconds,
        status="queued",
        container_name=f"labbatch-{user.username}-{job_uid}",
        container_cleaned=False,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def queue_positions_map(db) -> dict[int, int]:
    rows = db.query(BatchJobModel.id).filter(
        BatchJobModel.status == "queued",
    ).order_by(BatchJobModel.created_at.asc(), BatchJobModel.id.asc()).all()
    return {job_id: idx + 1 for idx, (job_id,) in enumerate(rows)}


def serialize_batch_job(
    job: BatchJobModel,
    *,
    queue_positions: dict[int, int] | None = None,
    redact: bool = False,
    viewer_user_id: int | None = None,
) -> BatchJobResponse:
    qpos = (queue_positions or {}).get(job.id) if job.status == "queued" else None
    try:
        env_vars = {} if redact else json.loads(job.env_vars_json or "{}")
    except (TypeError, ValueError):
        env_vars = {}
    try:
        extract_paths = [] if redact else json.loads(job.extract_paths_json or "[]")
    except (TypeError, ValueError):
        extract_paths = []
    try:
        summary = json.loads(job.result_summary_json) if job.result_summary_json else None
    except (TypeError, ValueError):
        summary = None

    can_open_ws = (
        job.assigned_node_id == NODE_ID
        and job.started_at is not None
        and (viewer_user_id is None or viewer_user_id == job.user_id)
    )

    return BatchJobResponse(
        id=job.id,
        job_uid=job.job_uid,
        name=job.name,
        user_id=job.user_id,
        username=job.username,
        placement_mode=job.placement_mode,
        requested_node_id=job.requested_node_id,
        assigned_node_id=job.assigned_node_id,
        assigned_node_name=job.assigned_node_name,
        gpu_count=job.gpu_count,
        assigned_gpu_ids=job.assigned_gpu_ids or "",
        mem_limit_gb=job.mem_limit_gb,
        image=job.image,
        conda_env=None if redact else job.conda_env,
        setup_commands=None if redact else job.setup_commands,
        script_mode=job.script_mode,
        script_path=None if redact else job.script_path,
        inline_script=None if redact else job.inline_script,
        working_dir="" if redact else (job.working_dir or ""),
        env_vars=env_vars,
        output_dir="" if redact else job.output_dir,
        extract_paths=extract_paths,
        timeout_seconds=job.timeout_seconds,
        status=job.status,
        container_id=None if redact else job.container_id,
        container_name=None if redact else job.container_name,
        container_cleaned=bool(job.container_cleaned),
        exit_code=job.exit_code,
        oom_killed=bool(job.oom_killed),
        error_message=None if redact else job.error_message,
        result_summary=None if redact else summary,
        queue_position=qpos,
        can_open_in_workspace=False if redact else can_open_ws,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        cancel_requested_at=job.cancel_requested_at,
        cancelled_by=job.cancelled_by,
    )


def emit_batch_job_notification(db, job: BatchJobModel, *, rewarded_gpu_hours: int = 0) -> None:
    reward_suffix = f"同时获得 +{rewarded_gpu_hours} GPU 时本月配额奖励！" if rewarded_gpu_hours > 0 else ""
    event_map = {
        "succeeded": ("batch_job_succeeded", "排队任务已完成", f"任务「{job.name}」已成功运行结束（退出码 0），结果已写入工作区目录 {job.output_dir}，容器环境已清理。{reward_suffix}"),
        "failed": ("batch_job_failed", "排队任务运行失败", f"任务「{job.name}」运行失败（退出码 {job.exit_code if job.exit_code is not None else '未知'}）{f'：{job.error_message}' if job.error_message else ''}，日志与部分产出已保存至 {job.output_dir}，容器环境已清理。"),
        "timed_out": ("batch_job_timed_out", "排队任务已超时停止", f"任务「{job.name}」已超过运行时长上限被停止，日志与部分产出已保存至 {job.output_dir}，容器环境已清理。"),
        "cancelled": ("batch_job_cancelled", "排队任务已取消", f"任务「{job.name}」已被取消{f'（操作方：{job.cancelled_by}）' if job.cancelled_by else ''}。"),
    }
    entry = event_map.get(job.status)
    if not entry:
        return
    ntype, title, message = entry
    event_key = f"batch-job-{job.id}-{job.status}"
    exists = db.query(UserNotificationModel).filter(
        UserNotificationModel.user_id == job.user_id,
        UserNotificationModel.event_key == event_key,
    ).first()
    if exists:
        return
    db.add(UserNotificationModel(
        user_id=job.user_id,
        event_key=event_key,
        type=ntype,
        title=title,
        message=message,
        batch_job_id=job.id,
        container_name=job.name,
        created_at=datetime.now(),
    ))


def request_cancel_batch_job(db, job: BatchJobModel, actor: str) -> BatchJobModel:
    with worker_gpu_lock:
        db.refresh(job)
        if job.status in TERMINAL_BATCH_STATUSES:
            return job
        now = datetime.now()
        if job.status == "queued":
            updated = db.query(BatchJobModel).filter(
                BatchJobModel.id == job.id,
                BatchJobModel.status == "queued",
            ).update(
                {
                    BatchJobModel.status: "cancelled",
                    BatchJobModel.cancel_requested_at: now,
                    BatchJobModel.cancelled_by: actor,
                    BatchJobModel.finished_at: now,
                    BatchJobModel.container_cleaned: True,
                },
                synchronize_session=False,
            )
            if updated == 1:
                db.refresh(job)
                emit_batch_job_notification(db, job)
                db.commit()
                db.refresh(job)
                return job
            db.refresh(job)
            if job.status in TERMINAL_BATCH_STATUSES:
                return job
        # starting / running / finalizing: 标记取消请求，交由调度器停止、提取部分产出并清理容器
        if not job.cancel_requested_at:
            job.cancel_requested_at = now
            job.cancelled_by = actor
            db.commit()
            db.refresh(job)
        return job
