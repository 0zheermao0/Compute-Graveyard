"""单卡分配模式（抢占式 SSH vs 排队式任务）、平滑排空 Drain 与 Master/Worker 同步测试"""
from datetime import datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import admin as admin_api
from app.api import agent as agent_api
from app.api import containers as containers_api
from app.api import dashboard as dashboard_api
from app.auth import get_current_admin, get_current_user, get_current_user_or_personal
from app.database import Base, get_db
from app.database_models import (
    BatchJobModel,
    ComputeNodeModel,
    ContainerModel,
    GpuModeModel,
    UserModel,
    UserNotificationModel,
)
from app.remote_agent import RemoteAgentClient, RemoteAgentError


def _make_env(monkeypatch, *, role="standalone", node_id="local"):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    import app.database as database_mod
    monkeypatch.setattr(database_mod, "SessionLocal", Session)
    db = Session()

    admin_user = UserModel(
        username="admin",
        hashed_password="x",
        role="admin",
        approved=1,
        disk_usage_scan_complete=True,
    )
    alice = UserModel(
        username="alice",
        hashed_password="x",
        role="user",
        approved=1,
        max_gpus_per_user=4,
        disk_usage_scan_complete=True,
    )
    bob = UserModel(
        username="bob",
        hashed_password="x",
        role="user",
        approved=1,
        max_gpus_per_user=4,
        disk_usage_scan_complete=True,
    )
    db.add_all([admin_user, alice, bob])
    db.add(ComputeNodeModel(id=node_id, name="Local Node", base_url="", public_host="10.0.0.1", enabled=True, schedulable=True))
    db.commit()
    db.refresh(admin_user)
    db.refresh(alice)
    db.refresh(bob)

    for mod in (admin_api, agent_api, containers_api, dashboard_api):
        if hasattr(mod, "NODE_ROLE"):
            monkeypatch.setattr(mod, "NODE_ROLE", role)
        if hasattr(mod, "NODE_ID"):
            monkeypatch.setattr(mod, "NODE_ID", node_id)
    import app.gpu_mode_service as gpu_mode_service
    import app.node_service as node_service
    import app.worker_share as worker_share
    monkeypatch.setattr(gpu_mode_service, "NODE_ROLE", role)
    monkeypatch.setattr(gpu_mode_service, "NODE_ID", node_id)
    monkeypatch.setattr(node_service, "NODE_ROLE", role)
    monkeypatch.setattr(node_service, "NODE_ID", node_id)
    monkeypatch.setattr(worker_share, "NODE_ROLE", role)
    monkeypatch.setattr(worker_share, "NODE_ID", node_id)

    state = {"user": admin_user}
    app = FastAPI()
    app.include_router(admin_api.router, prefix="/api/admin")
    app.include_router(containers_api.router, prefix="/api/containers")
    app.include_router(dashboard_api.router, prefix="/api/dashboard")
    app.include_router(agent_api.router, prefix="/api/agent/v1")

    def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_admin] = lambda: admin_user
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_current_user_or_personal] = lambda: state["user"]

    return TestClient(app), db, state, admin_user, alice, bob


def test_standalone_gpu_mode_drain_blocks_ssh_and_rejects_pending_share(monkeypatch):
    client, db, state, admin_user, alice, bob = _make_env(monkeypatch, role="standalone")

    fake_gpus = [
        {"index": 0, "name": "RTX 4090", "memory_used_mb": 100, "memory_total_mb": 24576, "memory_percent": 0.4, "temperature": 40, "utilization": 1},
        {"index": 1, "name": "RTX 4090", "memory_used_mb": 100, "memory_total_mb": 24576, "memory_percent": 0.4, "temperature": 40, "utilization": 1},
    ]
    # Alice 运行中的 SSH 容器占着 GPU 0；Bob 有一个待审批的 GPU 0 共用申请
    alice_c = ContainerModel(
        container_id="cid-alice-0",
        name="labgpu-alice-1",
        user_id=alice.id,
        node_id="local",
        node_name="Local Node",
        access_host="10.0.0.1",
        gpu_ids="0",
        ssh_port=20001,
        status="running",
        expires_at=datetime.now() + timedelta(days=2),
    )
    bob_pending = ContainerModel(
        container_id="pending-bob-0",
        name="labgpu-bob-pend",
        user_id=bob.id,
        node_id="local",
        node_name="Local Node",
        access_host="10.0.0.1",
        gpu_ids="0",
        ssh_port=0,
        status="pending_share_approval",
        expires_at=datetime.now() + timedelta(days=3650),
        pending_share_json='{"lease_days": 2, "approvers": [{"user_id": ' + str(alice.id) + ', "username": "alice", "approved": false}]}',
    )
    db.add_all([alice_c, bob_pending])
    db.commit()

    runtime_containers = [
        {"container_id": "cid-alice-0", "name": "labgpu-alice-1", "status": "running", "username": "alice", "gpu_ids": "0", "kind": "ssh", "ssh_port": 20001, "extra_ports": {}},
    ]
    monkeypatch.setattr("app.node_service.get_gpu_info", lambda: fake_gpus)
    monkeypatch.setattr("app.node_service.list_managed_containers", lambda: list(runtime_containers))
    monkeypatch.setattr("app.node_service.get_system_load", lambda: {"cpu_percent": 5.0, "memory_used_gb": 4.0, "memory_total_gb": 64.0, "memory_percent": 6.2, "disk_free_gb": 500.0, "disk_total_gb": 1000.0})
    monkeypatch.setattr("app.api.dashboard.get_gpu_info", lambda: fake_gpus)
    monkeypatch.setattr("app.api.dashboard.get_system_load", lambda: {"cpu_percent": 5.0, "memory_used_gb": 4.0, "memory_total_gb": 64.0, "memory_percent": 6.2, "disk_free_gb": 500.0, "disk_total_gb": 1000.0})
    monkeypatch.setattr("app.api.containers.check_user_can_provision", lambda db, user, commit=True: type("Q", (), {"allowed": True, "scan_complete": True})())

    # 1. 默认全部为 preemptive_ssh
    res = client.get("/api/admin/gpu-modes")
    assert res.status_code == 200
    assert [g["mode"] for g in res.json()[0]["gpus"]] == ["preemptive_ssh", "preemptive_ssh"]

    # 2. 切换 GPU 0 为 queued_batch -> 平滑排空（draining=True），alice 容器不受中断，bob 待审批自动驳回
    switch = client.put("/api/admin/nodes/local/gpus/0/mode", json={"mode": "queued_batch"})
    assert switch.status_code == 200
    body = switch.json()
    assert body["mode"] == "queued_batch"
    assert body["draining"] is True
    assert body["drain_reason"] == "waiting_ssh_exit"
    assert body["rejected_pending_shares"] == 1

    db.refresh(alice_c)
    db.refresh(bob_pending)
    assert alice_c.status == "running"
    assert bob_pending.status == "share_rejected"
    notif = db.query(UserNotificationModel).filter_by(user_id=bob.id, type="gpu_mode_share_rejected").first()
    assert notif is not None

    # 3. 新 SSH 申请 GPU 0 被拒绝
    state["user"] = bob
    apply_res = client.post("/api/containers/apply", json={"gpu_ids": [0], "lease_days": 1, "placement_mode": "local"})
    assert apply_res.status_code == 400
    assert "排队式任务模式" in apply_res.json()["detail"]

    # 4. Dashboard & /available 正确反映 GPU 0 不可用于 SSH
    dash = client.get("/api/dashboard").json()
    g0 = next(s for s in dash["gpu_sharing"] if s["gpu_index"] == 0)
    g1 = next(s for s in dash["gpu_sharing"] if s["gpu_index"] == 1)
    assert g0["mode"] == "queued_batch"
    assert g0["draining"] is True
    assert g0["selectable"] is False
    assert g1["mode"] == "preemptive_ssh"
    assert g1["selectable"] is True

    avail = client.get("/api/dashboard/available").json()
    assert [g["index"] for g in avail[0]["gpus"]] == [1]


def test_master_worker_gpu_mode_sync_fail_closed_and_worker_enforcement(monkeypatch):
    client, db, state, admin_user, alice, _ = _make_env(monkeypatch, role="master", node_id="master-1")
    worker = ComputeNodeModel(
        id="worker-1",
        name="Worker 1",
        base_url="http://10.0.0.2:9000",
        public_host="10.0.0.2",
        agent_token="secret-token",
        enabled=True,
        schedulable=True,
    )
    db.add(worker)
    db.commit()

    worker_inv = {
        "node_id": "worker-1",
        "node_name": "Worker 1",
        "gpus": [{"index": 0, "name": "A100", "memory_used_mb": 0, "memory_total_mb": 81920, "memory_percent": 0.0, "temperature": 30, "utilization": 0}],
        "gpu_modes": {"0": "preemptive_ssh"},
        "containers": [],
        "owners": [],
        "system_load": {"cpu_percent": 1.0, "memory_used_gb": 1.0, "memory_total_gb": 64.0, "memory_percent": 1.5, "disk_free_gb": 500.0, "disk_total_gb": 1000.0},
    }
    monkeypatch.setattr(RemoteAgentClient, "inventory", lambda self: worker_inv)

    # 远端 Worker 同步失败时 fail-closed，不得写入 Master DB
    def fail_set(self, gpu_index, mode):
        raise RemoteAgentError("worker unreachable")

    monkeypatch.setattr(RemoteAgentClient, "set_gpu_mode", fail_set)
    res_fail = client.put("/api/admin/nodes/worker-1/gpus/0/mode", json={"mode": "queued_batch"})
    assert res_fail.status_code == 502
    assert db.query(GpuModeModel).filter_by(node_id="worker-1", gpu_index=0).first() is None

    # 远端 Worker 同步成功则落库
    synced = []
    monkeypatch.setattr(RemoteAgentClient, "set_gpu_mode", lambda self, idx, mode: synced.append((idx, mode)) or {"ok": True})
    res_ok = client.put("/api/admin/nodes/worker-1/gpus/0/mode", json={"mode": "queued_batch"})
    assert res_ok.status_code == 200
    assert synced == [(0, "queued_batch")]
    assert db.query(GpuModeModel).filter_by(node_id="worker-1", gpu_index=0).first().mode == "queued_batch"


def test_worker_agent_enforces_synced_batch_gpu_mode(monkeypatch):
    client, db, state, _, _, _ = _make_env(monkeypatch, role="worker", node_id="worker-1")
    monkeypatch.setattr(agent_api, "AGENT_API_TOKEN", "tok-123")
    monkeypatch.setattr("app.worker_share.list_managed_containers", lambda: [])
    monkeypatch.setattr("app.api.agent.list_managed_containers", lambda: [])

    headers = {"Authorization": "Bearer tok-123"}
    r_mode = client.put("/api/agent/v1/gpu-modes/0", json={"mode": "queued_batch"}, headers=headers)
    assert r_mode.status_code == 200

    r_create = client.post(
        "/api/agent/v1/containers",
        json={"name": "labgpu-alice-1", "username": "alice", "gpu_ids": [0], "mem_limit_gb": 16},
        headers=headers,
    )
    assert r_create.status_code == 409
    assert "排队任务模式" in r_create.json()["detail"]


def test_worker_admin_can_manage_local_gpu_modes_and_master_adopts_newer_worker_change(monkeypatch):
    client, db, state, admin_user, _, _ = _make_env(monkeypatch, role="worker", node_id="worker-1")
    fake_gpus = [
        {"index": 0, "name": "RTX 4090", "memory_used_mb": 0, "memory_total_mb": 24576, "memory_percent": 0.0, "temperature": 35, "utilization": 0},
        {"index": 1, "name": "RTX 4090", "memory_used_mb": 0, "memory_total_mb": 24576, "memory_percent": 0.0, "temperature": 35, "utilization": 0},
    ]
    monkeypatch.setattr("app.node_service.get_gpu_info", lambda: fake_gpus)
    monkeypatch.setattr("app.node_service.list_managed_containers", lambda: [])
    monkeypatch.setattr("app.node_service.get_system_load", lambda: {"cpu_percent": 1.0, "memory_used_gb": 1.0, "memory_total_gb": 64.0, "memory_percent": 1.5, "disk_free_gb": 500.0, "disk_total_gb": 1000.0})

    # Worker 管理员可查看本机显卡模式
    res = client.get("/api/admin/gpu-modes")
    assert res.status_code == 200
    assert len(res.json()) == 1
    assert res.json()[0]["node"]["id"] == "worker-1"
    assert [g["mode"] for g in res.json()[0]["gpus"]] == ["preemptive_ssh", "preemptive_ssh"]

    # Worker 管理员可自行切换本机 GPU 1 为排队任务模式
    upd = client.put("/api/admin/nodes/worker-1/gpus/1/mode", json={"mode": "queued_batch"})
    assert upd.status_code == 200
    assert upd.json()["mode"] == "queued_batch"
    assert db.query(GpuModeModel).filter_by(node_id="worker-1", gpu_index=1).one().mode == "queued_batch"

    # Worker 管理员不能越权修改其他节点
    forbidden = client.put("/api/admin/nodes/other-node/gpus/0/mode", json={"mode": "queued_batch"})
    assert forbidden.status_code == 403

    # Master 轮询收到 Worker 上报的更新时间戳时，应采纳 Worker 本地设置而不回写覆盖
    from app import gpu_mode_service
    from app.node_service import local_inventory
    worker_inv = local_inventory(db)
    assert worker_inv["gpu_modes"]["1"] == "queued_batch"
    assert "1" in worker_inv["gpu_mode_updated_at"]

    # 模拟 Master 数据库独立视图
    m_client, m_db, _, _, _, _ = _make_env(monkeypatch, role="master", node_id="master-1")
    w_node = ComputeNodeModel(
        id="worker-1",
        name="Worker 1",
        base_url="http://10.0.0.2:9000",
        public_host="10.0.0.2",
        agent_token="tok",
        enabled=True,
        schedulable=True,
    )
    m_db.add(w_node)
    m_db.commit()

    pushed = []
    monkeypatch.setattr(RemoteAgentClient, "sync_gpu_modes", lambda self, modes: pushed.append(modes) or {"ok": True})
    gpu_mode_service.sync_worker_gpu_modes_if_drifted(m_db, w_node, worker_inv)
    assert pushed == []
    assert m_db.query(GpuModeModel).filter_by(node_id="worker-1", gpu_index=1).one().mode == "queued_batch"
