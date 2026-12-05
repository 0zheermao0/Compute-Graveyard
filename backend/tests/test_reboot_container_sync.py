"""服务器异常重启后的容器自动拉起、重启策略、端口保护与状态同步测试"""
import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace

from docker.errors import DockerException, NotFound
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import docker_service, node_service, scheduler
from app.database import Base
from app.database_models import (
    ComputeNodeModel,
    ContainerModel,
    GpuHourUsageSegmentModel,
    UserModel,
    UserNotificationModel,
)
from app.gpu_hours_service import open_container_gpu_segment


def _make_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = Session()
    user = UserModel(username="alice", hashed_password="x", role="user", approved=1)
    db.add(user)
    db.add(ComputeNodeModel(id="local", name="Local", base_url="", public_host="127.0.0.1", enabled=True, schedulable=True))
    db.commit()
    db.refresh(user)
    return db, user


def test_create_container_sets_unless_stopped_and_stop_clears_policy(monkeypatch, tmp_path):
    run_calls = []
    update_calls = []
    stopped = []

    class FakeContainer:
        def __init__(self, cid="cid-1"):
            self.id = cid
            self.status = "running"

        def update(self, **kwargs):
            update_calls.append(kwargs)

        def stop(self):
            stopped.append(self.id)
            self.status = "exited"

    fake_c = FakeContainer()
    fake_client = SimpleNamespace(
        images=SimpleNamespace(get=lambda img: object()),
        containers=SimpleNamespace(
            run=lambda *args, **kwargs: (run_calls.append(kwargs), fake_c)[1],
            get=lambda cid: fake_c,
        ),
    )
    monkeypatch.setattr(docker_service, "get_docker_client", lambda: fake_client)
    monkeypatch.setattr(docker_service, "allocate_service_ports", lambda: {8888: 30001})

    cid, _, _ = docker_service.create_container(
        "labgpu-alice-1", "alice", [0], 20001, mem_limit_gb=16, workspace_path=str(tmp_path)
    )
    assert cid == "cid-1"
    assert run_calls[0]["restart_policy"] == {"Name": "unless-stopped"}

    assert docker_service.stop_container("cid-1") is True
    assert update_calls == [{"restart_policy": {"Name": "no"}}]
    assert stopped == ["cid-1"]


def test_port_allocation_respects_exited_container_port_bindings(monkeypatch):
    exited = SimpleNamespace(
        id="exited-1",
        status="exited",
        attrs={
            "NetworkSettings": {"Ports": {}},
            "HostConfig": {
                "PortBindings": {
                    "22/tcp": [{"HostPort": "20000"}],
                    "8888/tcp": [{"HostPort": "30000"}],
                }
            },
        },
    )
    monkeypatch.setattr(
        docker_service,
        "get_docker_client",
        lambda: SimpleNamespace(containers=SimpleNamespace(list=lambda all=True: [exited])),
    )
    assert 20000 in docker_service.get_used_ssh_ports()
    assert {20000, 30000}.issubset(docker_service.get_used_host_ports())


def test_merge_accepts_and_preserves_unless_stopped_policy(monkeypatch, tmp_path):
    created_kwargs = []
    pw_hash = hashlib.sha256(b"secret").hexdigest()

    class FakeOld:
        def __init__(self):
            self.id = "old-cid"
            self.name = "labgpu-alice-1"
            self.status = "running"
            self.attrs = {
                "Config": {
                    "Labels": {
                        "compute-graveyard.managed": "true",
                        "compute-graveyard.username": "alice",
                        "compute-graveyard.gpu_ids": "0",
                    },
                    "Env": ["SSH_PASSWORD=secret"],
                },
                "HostConfig": {
                    "NetworkMode": "bridge",
                    "RestartPolicy": {"Name": "unless-stopped"},
                    "PortBindings": {"22/tcp": [{"HostPort": "20001"}]},
                    "Memory": 16 * 1024**3,
                    "MemorySwap": -1,
                    "ShmSize": 32 * 1024**3,
                },
                "Mounts": [{"Destination": "/workspace", "Source": str(tmp_path), "RW": True, "Type": "bind"}],
            }

        def reload(self):
            pass

        def stop(self):
            self.status = "exited"

        def commit(self, **kwargs):
            return SimpleNamespace(id="img-1", attrs={"Config": {"Env": ["SSH_PASSWORD="]}})

        def rename(self, new_name):
            self.name = new_name

    class FakeNew:
        def __init__(self):
            self.id = "new-cid"
            self.status = "created"

        def start(self):
            self.status = "running"

        def reload(self):
            pass

    old_c = FakeOld()
    new_c = FakeNew()

    def get_c(ident):
        if ident in {old_c.id, old_c.name}:
            return old_c
        raise NotFound("missing")

    fake_client = SimpleNamespace(
        containers=SimpleNamespace(
            get=get_c,
            create=lambda *args, **kwargs: (created_kwargs.append(kwargs), new_c)[1],
        ),
        images=SimpleNamespace(remove=lambda *a, **kw: None),
    )
    monkeypatch.setattr(docker_service, "get_docker_client", lambda: fake_client)

    new_id = docker_service.merge_container_gpus(
        "old-cid", "labgpu-alice-1", "alice", [0], [0, 1], 20001, {}, pw_hash, 32, workspace_path=str(tmp_path)
    )
    assert new_id == "new-cid"
    assert created_kwargs[0]["restart_policy"] == {"Name": "unless-stopped"}


def test_reconcile_restarts_exited_handles_expired_missing_failed_and_ghost(monkeypatch):
    db, user = _make_db()
    now = datetime(2026, 12, 5, 12, 0, 0)

    # 1. 未到期但宿主机重启后处于 exited -> 应自动拉起
    c_reboot = ContainerModel(
        container_id="cid-reboot",
        name="labgpu-alice-reboot",
        user_id=user.id,
        node_id="local",
        gpu_ids="0",
        ssh_port=20001,
        status="running",
        expires_at=now + timedelta(days=1),
        gpu_idle_low_since=now - timedelta(hours=3),
    )
    # 2. 正常运行中（旧容器）-> 静默升级重启策略为 unless-stopped
    c_healthy = ContainerModel(
        container_id="cid-healthy",
        name="labgpu-alice-healthy",
        user_id=user.id,
        node_id="local",
        gpu_ids="1",
        ssh_port=20002,
        status="running",
        expires_at=now + timedelta(days=1),
    )
    # 3. 停机期间已过期且处于 exited -> 不应拉起，直接落库 stopped(expired) 且按到期时间封账
    c_expired = ContainerModel(
        container_id="cid-expired",
        name="labgpu-alice-expired",
        user_id=user.id,
        node_id="local",
        gpu_ids="2",
        ssh_port=20003,
        status="running",
        expires_at=now - timedelta(hours=2),
    )
    # 4. 宿主机容器彻底不存在 -> 归档 removed，释放配额并通知
    c_missing = ContainerModel(
        container_id="cid-missing",
        name="labgpu-alice-missing",
        user_id=user.id,
        node_id="local",
        gpu_ids="3",
        ssh_port=20004,
        status="running",
        expires_at=now + timedelta(days=1),
    )
    # 5. 未到期且 exited，但拉起失败 -> 同步为 stopped(runtime_sync_failed)，关闭计费并通知
    c_fail = ContainerModel(
        container_id="cid-fail",
        name="labgpu-alice-fail",
        user_id=user.id,
        node_id="local",
        gpu_ids="4",
        ssh_port=20005,
        status="running",
        expires_at=now + timedelta(days=1),
    )
    # 6. 数据库为 stopped，但宿主机幽灵运行 -> 强制停止
    c_ghost = ContainerModel(
        container_id="cid-ghost",
        name="labgpu-alice-ghost",
        user_id=user.id,
        node_id="local",
        gpu_ids="5",
        ssh_port=20006,
        status="stopped",
        stop_reason="admin",
        stopped_at=now - timedelta(hours=1),
        expires_at=now + timedelta(days=1),
    )
    db.add_all([c_reboot, c_healthy, c_expired, c_missing, c_fail, c_ghost])
    db.flush()
    for c in (c_reboot, c_healthy, c_expired, c_missing, c_fail):
        open_container_gpu_segment(db, c, now=now - timedelta(hours=5))
    db.commit()

    monkeypatch.setattr(scheduler, "NODE_ID", "local")
    monkeypatch.setattr(scheduler, "NODE_ROLE", "standalone")
    monkeypatch.setattr(
        scheduler,
        "list_managed_containers",
        lambda: [
            {"container_id": "cid-reboot", "name": "labgpu-alice-reboot", "status": "exited"},
            {"container_id": "cid-healthy", "name": "labgpu-alice-healthy", "status": "running"},
            {"container_id": "cid-expired", "name": "labgpu-alice-expired", "status": "exited"},
            {"container_id": "cid-fail", "name": "labgpu-alice-fail", "status": "exited"},
            {"container_id": "cid-ghost", "name": "labgpu-alice-ghost", "status": "running"},
        ],
    )
    monkeypatch.setattr(scheduler, "is_managed_container", lambda cid: None if cid == "cid-missing" else True)

    policy_updates = []
    monkeypatch.setattr(
        scheduler,
        "ensure_container_restart_policy",
        lambda cid, policy="unless-stopped": policy_updates.append((cid, policy)) or True,
    )
    started_cids = []

    def fake_start(db_, c_):
        started_cids.append(c_.container_id)
        if c_.container_id == "cid-reboot":
            return "running"
        return "error"

    stopped_cids = []
    monkeypatch.setattr(scheduler, "start_on_node", fake_start)
    monkeypatch.setattr(scheduler, "stop_on_node", lambda db_, c_: stopped_cids.append(c_.container_id) or True)

    stats = scheduler.reconcile_container_runtime_states(db, now=now)
    assert stats == {
        "restarted": 1,
        "stopped_expired": 1,
        "stopped_failed": 1,
        "archived_missing": 1,
        "stopped_ghost": 1,
    }

    # 验证各容器最终状态与计费封账
    db.refresh(c_reboot)
    assert c_reboot.status == "running"
    assert c_reboot.gpu_idle_low_since is None
    assert "cid-reboot" in started_cids

    assert ("cid-healthy", "unless-stopped") in policy_updates

    db.refresh(c_expired)
    assert c_expired.status == "stopped"
    assert c_expired.stop_reason == "expired"
    assert c_expired.stopped_at == now - timedelta(hours=2)
    assert ("cid-expired", "no") in policy_updates
    exp_seg = db.query(GpuHourUsageSegmentModel).filter_by(container_id=c_expired.id).one()
    assert exp_seg.ended_at == now - timedelta(hours=2)

    db.refresh(c_missing)
    assert c_missing.status == "removed"
    assert c_missing.container_id is None
    miss_seg = db.query(GpuHourUsageSegmentModel).filter_by(container_id=c_missing.id).one()
    assert miss_seg.ended_at == now

    db.refresh(c_fail)
    assert c_fail.status == "stopped"
    assert c_fail.stop_reason == "runtime_sync_failed"
    fail_seg = db.query(GpuHourUsageSegmentModel).filter_by(container_id=c_fail.id).one()
    assert fail_seg.ended_at == now

    assert stopped_cids == ["cid-ghost"]

    notifs = {n.type for n in db.query(UserNotificationModel).filter_by(user_id=user.id).all()}
    assert {"container_runtime_missing", "container_sync_stopped"}.issubset(notifs)


def test_reconcile_skips_node_when_docker_daemon_unavailable(monkeypatch):
    db, user = _make_db()
    now = datetime(2026, 12, 5, 12, 0, 0)
    c = ContainerModel(
        container_id="cid-1",
        name="labgpu-alice-1",
        user_id=user.id,
        node_id="local",
        gpu_ids="0",
        ssh_port=20001,
        status="running",
        expires_at=now + timedelta(days=1),
    )
    db.add(c)
    db.commit()

    monkeypatch.setattr(scheduler, "NODE_ID", "local")
    monkeypatch.setattr(
        scheduler,
        "list_managed_containers",
        lambda: (_ for _ in ()).throw(RuntimeError("daemon still starting")),
    )
    stats = scheduler.reconcile_container_runtime_states(db, now=now)
    assert all(v == 0 for v in stats.values())
    db.refresh(c)
    assert c.status == "running"
    assert c.container_id == "cid-1"
