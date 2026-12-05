"""单卡分配模式管理（抢占式 SSH vs 排队式任务）与平滑排空（Drain）语义"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Iterable

from app.config import NODE_ID, NODE_ROLE
from app.database_models import BatchJobModel, ComputeNodeModel, ContainerModel, GpuModeModel, ShareRequestModel, UserNotificationModel
from app.remote_agent import RemoteAgentClient, RemoteAgentError
from app.worker_share import worker_gpu_lock

logger = logging.getLogger(__name__)

GPU_MODE_PREEMPTIVE_SSH = "preemptive_ssh"
GPU_MODE_QUEUED_BATCH = "queued_batch"
VALID_GPU_MODES = {GPU_MODE_PREEMPTIVE_SSH, GPU_MODE_QUEUED_BATCH}

ACTIVE_BATCH_STATUSES = ("starting", "running", "finalizing")


def parse_gpu_id_list(value: str | None) -> list[int]:
    if not value:
        return []
    result: list[int] = []
    for part in str(value).split(","):
        text = part.strip()
        if text.isdigit():
            result.append(int(text))
    return result


def get_node_gpu_modes(db, node_id: str) -> dict[int, str]:
    rows = db.query(GpuModeModel).filter(GpuModeModel.node_id == node_id).all()
    modes: dict[int, str] = {}
    for row in rows:
        mode = row.mode if row.mode in VALID_GPU_MODES else GPU_MODE_PREEMPTIVE_SSH
        modes[int(row.gpu_index)] = mode
    return modes


def get_node_gpu_mode_timestamps(db, node_id: str) -> dict[int, datetime]:
    rows = db.query(GpuModeModel).filter(GpuModeModel.node_id == node_id).all()
    return {
        int(row.gpu_index): row.updated_at
        for row in rows
        if row.updated_at is not None
    }


def get_gpu_mode(db, node_id: str, gpu_index: int) -> str:
    row = db.query(GpuModeModel).filter(
        GpuModeModel.node_id == node_id,
        GpuModeModel.gpu_index == int(gpu_index),
    ).first()
    if not row or row.mode not in VALID_GPU_MODES:
        return GPU_MODE_PREEMPTIVE_SSH
    return row.mode


def upsert_gpu_mode_row(db, node_id: str, gpu_index: int, mode: str, admin_id: int | None = None) -> GpuModeModel:
    if mode not in VALID_GPU_MODES:
        raise ValueError(f"无效的 GPU 模式: {mode}")
    row = db.query(GpuModeModel).filter(
        GpuModeModel.node_id == node_id,
        GpuModeModel.gpu_index == int(gpu_index),
    ).first()
    now = datetime.now()
    if row:
        row.mode = mode
        row.updated_by = admin_id
        row.updated_at = now
    else:
        row = GpuModeModel(
            node_id=node_id,
            gpu_index=int(gpu_index),
            mode=mode,
            updated_by=admin_id,
            updated_at=now,
        )
        db.add(row)
    return row


def find_batch_mode_gpus(db, node_id: str, gpu_ids: Iterable[int]) -> list[int]:
    modes = get_node_gpu_modes(db, node_id)
    return sorted(gid for gid in set(int(x) for x in gpu_ids) if modes.get(gid, GPU_MODE_PREEMPTIVE_SSH) == GPU_MODE_QUEUED_BATCH)


def active_batch_jobs_by_gpu(db, node_id: str) -> dict[int, BatchJobModel]:
    rows = db.query(BatchJobModel).filter(
        BatchJobModel.assigned_node_id == node_id,
        BatchJobModel.status.in_(ACTIVE_BATCH_STATUSES),
    ).all()
    mapping: dict[int, BatchJobModel] = {}
    for job in rows:
        for gid in parse_gpu_id_list(job.assigned_gpu_ids):
            mapping[gid] = job
    return mapping


def runtime_batch_gpu_ids(inventory: dict | None) -> set[int]:
    if not inventory:
        return set()
    occupied: set[int] = set()
    for row in inventory.get("containers", []):
        if row.get("kind") != "batch_job":
            continue
        if row.get("status") not in {"running", "created", "restarting"}:
            continue
        occupied.update(parse_gpu_id_list(row.get("gpu_ids")))
    return occupied


def runtime_ssh_gpu_ids(inventory: dict | None) -> set[int]:
    if not inventory:
        return set()
    occupied: set[int] = set()
    for row in inventory.get("containers", []):
        if row.get("kind") == "batch_job":
            continue
        if row.get("status") not in {"running", "merging"} and not str(row.get("name") or "").endswith("-merge-old"):
            continue
        occupied.update(parse_gpu_id_list(row.get("gpu_ids")))
    return occupied


def compute_drain_state(mode: str, has_ssh_workload: bool, has_batch_workload: bool) -> tuple[bool, str | None]:
    if mode == GPU_MODE_QUEUED_BATCH and has_ssh_workload:
        return True, "waiting_ssh_exit"
    if mode == GPU_MODE_PREEMPTIVE_SSH and has_batch_workload:
        return True, "waiting_batch_exit"
    return False, None


def reject_pending_shares_for_batch_gpu(db, node_id: str, gpu_index: int) -> int:
    """将目标 GPU 上尚未完成的 SSH 共用待审批申请自动驳回，避免切换模式后竞态落地。"""
    pending_rows = db.query(ContainerModel).filter(
        ContainerModel.node_id == node_id,
        ContainerModel.status == "pending_share_approval",
    ).all()
    rejected = 0
    now = datetime.now()
    for row in pending_rows:
        gids = parse_gpu_id_list(row.gpu_ids)
        if gpu_index not in gids:
            continue
        payload = None
        if row.pending_share_json:
            try:
                payload = json.loads(row.pending_share_json)
            except (TypeError, ValueError):
                payload = None
        # 若为远端 Worker 共用申请，尽力取消 Worker 侧挂起单
        if payload and payload.get("request_id") and node_id != NODE_ID:
            node = db.query(ComputeNodeModel).filter(ComputeNodeModel.id == node_id).first()
            if node and node.base_url and node.agent_token:
                try:
                    RemoteAgentClient(node.base_url, node.agent_token).cancel_share(payload["request_id"])
                except RemoteAgentError:
                    logger.warning("切换 GPU 模式时取消远端共用申请 %s 失败", payload["request_id"])
        row.status = "share_rejected"
        row.pending_share_json = None
        row.removal_reason = f"GPU {gpu_index} 已切换为排队任务模式"
        event_key = f"gpu-mode-share-rejected-{row.id}-{gpu_index}"
        exists = db.query(UserNotificationModel).filter(
            UserNotificationModel.user_id == row.user_id,
            UserNotificationModel.event_key == event_key,
        ).first()
        if not exists:
            db.add(UserNotificationModel(
                user_id=row.user_id,
                event_key=event_key,
                type="gpu_mode_share_rejected",
                title="GPU 共用申请已取消",
                message=f"节点 {node_id} 的 GPU {gpu_index} 已切换为排队式任务模式，原 SSH 共用申请（{row.name}）已自动驳回。",
                container_id=row.id,
                container_name=row.name,
                created_at=now,
            ))
        rejected += 1
    # 在 Worker 节点上同时驳回指向该 GPU 的 Master 跨节点共用请求（ShareRequestModel）
    if NODE_ROLE == "worker" and node_id == NODE_ID:
        for req_row in db.query(ShareRequestModel).filter(ShareRequestModel.state.in_(["pending", "approved"])).all():
            try:
                req_payload = json.loads(req_row.payload or "{}")
            except (TypeError, ValueError):
                continue
            req_gpus = {int(g) for g in req_payload.get("gpu_ids", []) if isinstance(g, int) or str(g).isdigit()}
            if gpu_index in req_gpus:
                req_row.state = "rejected"
                rejected += 1
    return rejected


def sync_worker_gpu_modes_if_drifted(db, node: ComputeNodeModel, inventory: dict | None) -> None:
    """双向对齐 Master 与 Worker 的 GPU 模式配置（支持 Worker 管理员自行调整本地模式）：
    - 若 Worker 上报了更新的 updated_at（或 Master 尚未记录而 Worker 已有显式配置），Master 采纳 Worker 最新配置；
    - 若 Master 的 updated_at 更新，则由 Master 推送同步至 Worker。
    """
    if NODE_ROLE != "master" or node.id == NODE_ID or not inventory or not node.base_url or not node.agent_token:
        return
    reported_raw = inventory.get("gpu_modes")
    if not isinstance(reported_raw, dict):
        return
    reported: dict[int, str] = {}
    for k, v in reported_raw.items():
        if str(k).isdigit() and v in VALID_GPU_MODES:
            reported[int(k)] = v

    reported_ts_raw = inventory.get("gpu_mode_updated_at")
    reported_ts: dict[int, datetime] = {}
    if isinstance(reported_ts_raw, dict):
        for k, v in reported_ts_raw.items():
            if str(k).isdigit() and isinstance(v, str):
                try:
                    reported_ts[int(k)] = datetime.fromisoformat(v)
                except ValueError:
                    pass

    master_rows = {
        int(row.gpu_index): row
        for row in db.query(GpuModeModel).filter(GpuModeModel.node_id == node.id).all()
    }
    gpu_indices = {int(g["index"]) for g in inventory.get("gpus", []) if isinstance(g, dict) and "index" in g}
    all_indices = gpu_indices | set(master_rows) | set(reported)

    adopt_from_worker: dict[int, str] = {}
    push_to_worker: dict[int, str] = {}

    for idx in all_indices:
        m_row = master_rows.get(idx)
        m_mode = m_row.mode if (m_row and m_row.mode in VALID_GPU_MODES) else GPU_MODE_PREEMPTIVE_SSH
        w_mode = reported.get(idx, GPU_MODE_PREEMPTIVE_SSH)
        if m_mode == w_mode:
            continue
        m_ts = m_row.updated_at if m_row else None
        w_ts = reported_ts.get(idx)
        # Worker 显式修改且时间更新（或 Master 尚无记录而 Worker 有显式记录）时，Master 采纳 Worker 侧配置
        if w_ts is not None and (m_ts is None or w_ts > m_ts):
            adopt_from_worker[idx] = w_mode
        elif m_row is None and idx in reported:
            adopt_from_worker[idx] = w_mode
        else:
            push_to_worker[idx] = m_mode

    if adopt_from_worker:
        for idx, mode in adopt_from_worker.items():
            row = upsert_gpu_mode_row(db, node.id, idx, mode)
            if idx in reported_ts:
                row.updated_at = reported_ts[idx]
        db.commit()

    if push_to_worker:
        final_modes = get_node_gpu_modes(db, node.id)
        payload = {str(idx): final_modes.get(idx, GPU_MODE_PREEMPTIVE_SSH) for idx in all_indices}
        try:
            RemoteAgentClient(node.base_url, node.agent_token).sync_gpu_modes(payload)
        except RemoteAgentError:
            logger.warning("同步 Worker %s GPU 模式漂移失败", node.id)


def set_node_gpu_mode(
    db,
    node: ComputeNodeModel,
    gpu_index: int,
    mode: str,
    admin_id: int | None = None,
    inventory: dict | None = None,
) -> dict:
    """设置指定节点指定 GPU 的模式（含远端 Worker 同步、平滑排空计算与冲突共用单驳回）。"""
    if mode not in VALID_GPU_MODES:
        raise ValueError("模式必须是 preemptive_ssh 或 queued_batch")
    if inventory is not None:
        known_gpus = {int(g["index"]) for g in inventory.get("gpus", [])}
        if gpu_index not in known_gpus:
            raise ValueError(f"节点 {node.id} 不存在 GPU {gpu_index}")

    if node.id != NODE_ID:
        # 远端节点先同步再落库（fail-closed）；落库阶段同样持锁，避免与本地并发申请/调和竞态
        RemoteAgentClient(node.base_url, node.agent_token).set_gpu_mode(gpu_index, mode)
    with worker_gpu_lock:
        upsert_gpu_mode_row(db, node.id, gpu_index, mode, admin_id=admin_id)
        rejected = reject_pending_shares_for_batch_gpu(db, node.id, gpu_index) if mode == GPU_MODE_QUEUED_BATCH else 0
        db.commit()

    has_ssh = gpu_index in runtime_ssh_gpu_ids(inventory)
    active_batch = active_batch_jobs_by_gpu(db, node.id).get(gpu_index)
    has_batch = active_batch is not None or gpu_index in runtime_batch_gpu_ids(inventory)
    draining, drain_reason = compute_drain_state(mode, has_ssh, has_batch)
    return {
        "node_id": node.id,
        "gpu_index": gpu_index,
        "mode": mode,
        "draining": draining,
        "drain_reason": drain_reason,
        "rejected_pending_shares": rejected,
    }
