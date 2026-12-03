import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, inspect, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import docker_service
from app.api import admin, auth, containers
from app.auth import create_access_token
from app.batch_job_service import validate_and_create_batch_job
from app.config import MAX_CONTAINER_MEMORY_GB, NODE_ID
from app.database import Base, _migrate_memory_quota, get_db
from app.database_models import ComputeNodeModel, ContainerModel, GpuModeModel, UserModel
from app.models import BatchJobCreateRequest, ContainerApplyRequest
from app.settings_service import load_settings, save_settings
from test_gpu_merge import state  # noqa: F401
from test_worker_share import master_share, user_headers  # noqa: F401


def test_memory_quota_migration_is_idempotent_and_preserves_existing_rows():
    engine = create_engine("sqlite:///:memory:")
    meta = MetaData()
    users = Table("users", meta, Column("id", Integer, primary_key=True), Column("username", String(64)))
    conts = Table("containers", meta, Column("id", Integer, primary_key=True), Column("name", String(128)))
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(users.insert().values(id=1, username="old"))
        conn.execute(conts.insert().values(id=1, name="old-box"))
    _migrate_memory_quota(engine)
    _migrate_memory_quota(engine)
    assert "max_memory_gb" in {col["name"] for col in inspect(engine).get_columns("users")}
    assert "mem_limit_gb" in {col["name"] for col in inspect(engine).get_columns("containers")}
    with engine.begin() as conn:
        conn.execute(text("UPDATE users SET max_memory_gb = 64 WHERE id = 1"))
        conn.execute(text("INSERT INTO users (id, username) VALUES (2, 'new')"))
    _migrate_memory_quota(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT max_memory_gb FROM users ORDER BY id")).scalars().all() == [64, None]
        assert conn.execute(text("SELECT mem_limit_gb FROM containers WHERE id = 1")).scalar() is None
    engine.dispose()


def test_memory_quota_admin_api_and_new_user_defaults(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine)
    db.add_all([
        UserModel(username="boss", hashed_password="x", role="admin", approved=1),
        UserModel(username="alice", hashed_password="x", role="user", approved=1),
    ])
    db.commit()
    alice = db.query(UserModel).filter_by(username="alice").one()
    assert alice.max_memory_gb is None

    app = FastAPI()
    app.include_router(admin.router, prefix="/api/admin")
    app.include_router(auth.router, prefix="/api/auth")
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(admin, "get_password_hash", lambda _: "x")
    with TestClient(app) as client:
        path = f"/api/admin/users/{alice.id}/memory-quota"
        headers = {"Authorization": f"Bearer {create_access_token({'sub': 'boss'})}"}
        non_admin = {"Authorization": f"Bearer {create_access_token({'sub': 'alice'})}"}
        assert client.put(path, json={"max_memory_gb": 64}).status_code == 401
        assert client.put(path, json={"max_memory_gb": 64}, headers=non_admin).status_code == 403
        assert client.get("/api/admin/users", headers=headers).json()[1]["max_memory_gb"] is None
        for bad in (0, -1, MAX_CONTAINER_MEMORY_GB + 1, 1.5, True, False, "64"):
            assert client.put(path, json={"max_memory_gb": bad}, headers=headers).status_code == 400
        for body in ({}, {"quota": 64}, {"max_memory_gb": 64, "extra": 1}, []):
            assert client.put(path, json=body, headers=headers).status_code == 400
        assert client.put("/api/admin/users/999/memory-quota", json={"max_memory_gb": 64}, headers=headers).status_code == 404

        assert client.put(path, json={"max_memory_gb": 96}, headers=headers).json() == {"id": alice.id, "max_memory_gb": 96}
        db.expire_all()
        assert db.get(UserModel, alice.id).max_memory_gb == 96
        assert client.get("/api/admin/users", headers=headers).json()[1]["max_memory_gb"] == 96

        # Reset back to global policy (null)
        assert client.put(path, json={"max_memory_gb": None}, headers=headers).json() == {"id": alice.id, "max_memory_gb": None}
        db.expire_all()
        assert db.get(UserModel, alice.id).max_memory_gb is None

        # New users default to following global policy (None)
        assert client.post("/api/admin/users", json={"username": "newadminuser", "password": "password"}, headers=headers).status_code == 200
        assert db.query(UserModel).filter_by(username="newadminuser").one().max_memory_gb is None
        assert client.post("/api/auth/register", json={"username": "newselfuser", "password": "password", "real_name": "Self", "contact_type": "wechat", "contact_value": "self"}).status_code == 200
        assert db.query(UserModel).filter_by(username="newselfuser").one().max_memory_gb is None
    db.close()
    engine.dispose()


def test_apply_request_validates_mem_limit_gb():
    for bad in (0, -4, True, False, 1.5, "16"):
        with pytest.raises(ValidationError):
            ContainerApplyRequest(cpu_only=True, mem_limit_gb=bad)
    assert ContainerApplyRequest(cpu_only=True).mem_limit_gb is None
    assert ContainerApplyRequest(cpu_only=True, mem_limit_gb=24).mem_limit_gb == 24


def test_application_policy_and_direct_apply_memory_controls(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine)
    node = ComputeNodeModel(id=NODE_ID, name="Local", public_host="localhost")
    alice = UserModel(username="alice", hashed_password="x", role="user", approved=1, max_gpus_per_user=4)
    db.add_all([node, alice])
    db.commit()

    save_settings(db, replace(load_settings(db), cpu_mem_gb=8, gpu_mem_gb_per_gpu=32, max_containers=20))
    monkeypatch.setattr(containers, "check_user_can_provision", lambda *a, **k: SimpleNamespace(allowed=True, scan_complete=True))
    monkeypatch.setattr(containers, "select_node", lambda *a, **k: (node, {}))
    monkeypatch.setattr(containers, "get_node", lambda *a, **k: node)
    monkeypatch.setattr(containers, "_max_gpu_sharing", lambda *a: 4)
    monkeypatch.setattr(containers, "MAX_CONTAINERS_PER_USER", 20)

    provisioned = []
    counter = [0]

    def fake_provision(n, name, username, gpu_ids, mem_limit_gb):
        counter[0] += 1
        provisioned.append((gpu_ids, mem_limit_gb))
        return {"container_id": f"cid-{counter[0]}", "ssh_port": 22000 + counter[0], "ssh_password": "pw"}

    monkeypatch.setattr(containers, "provision_on_node", fake_provision)

    # 1. Default user (max_memory_gb=None): follows global policy, can pick <= global, rejected > global
    policy = containers.application_policy(user=alice, db=db)
    assert policy["cpu_mem_gb"] == 8
    assert policy["gpu_mem_gb_per_gpu"] == 32
    assert policy["max_memory_gb"] is None
    assert policy["max_container_memory_gb"] == MAX_CONTAINER_MEMORY_GB

    res = containers.apply_container(ContainerApplyRequest(cpu_only=True), user=alice, db=db)
    assert res.container.mem_limit_gb == 8
    res = containers.apply_container(ContainerApplyRequest(cpu_only=True, mem_limit_gb=4), user=alice, db=db)
    assert res.container.mem_limit_gb == 4
    with pytest.raises(HTTPException) as exc:
        containers.apply_container(ContainerApplyRequest(cpu_only=True, mem_limit_gb=9), user=alice, db=db)
    assert exc.value.status_code == 400 and "当前配置上限（8 GB）" in exc.value.detail

    # 2. Personal cap higher than global (e.g. 128 GB): default stays global, user can request up to 128 GB
    alice.max_memory_gb = 128
    db.commit()
    assert containers.application_policy(user=alice, db=db)["max_memory_gb"] == 128

    res = containers.apply_container(ContainerApplyRequest(gpu_ids=[0]), user=alice, db=db)
    assert res.container.mem_limit_gb == 32
    res = containers.apply_container(ContainerApplyRequest(gpu_ids=[1], mem_limit_gb=128), user=alice, db=db)
    assert res.container.mem_limit_gb == 128
    res = containers.apply_container(ContainerApplyRequest(cpu_only=True, mem_limit_gb=64), user=alice, db=db)
    assert res.container.mem_limit_gb == 64
    with pytest.raises(HTTPException) as exc:
        containers.apply_container(ContainerApplyRequest(gpu_ids=[2], mem_limit_gb=129), user=alice, db=db)
    assert exc.value.status_code == 400 and "个人上限（128 GB）" in exc.value.detail

    # 3. Personal cap lower than global (e.g. 16 GB): default is clamped to 16 GB, cannot exceed 16 GB
    alice.max_memory_gb = 16
    db.commit()
    res = containers.apply_container(ContainerApplyRequest(gpu_ids=[2]), user=alice, db=db)
    assert res.container.mem_limit_gb == 16
    with pytest.raises(HTTPException) as exc:
        containers.apply_container(ContainerApplyRequest(gpu_ids=[3], mem_limit_gb=17), user=alice, db=db)
    assert exc.value.status_code == 400 and "个人上限（16 GB）" in exc.value.detail

    assert provisioned == [([], 8), ([], 4), ([0], 32), ([1], 128), ([], 64), ([2], 16)]
    db.close()
    engine.dispose()


def test_local_share_preserves_memory_and_rechecks_lowered_cap(state, monkeypatch):
    db, user, other, _ = state
    user.max_gpus_per_user = 4
    user.max_memory_gb = 96
    db.add(ContainerModel(
        container_id="occ", name="occ-box", user_id=other.id, node_id="local",
        gpu_ids="1", ssh_port=22002, status="running", expires_at=datetime.now() + timedelta(days=2),
    ))
    db.commit()
    provisioned = []
    monkeypatch.setattr(containers, "provision_on_node", lambda n, name, u, gpus, mem: (
        provisioned.append(mem) or {"container_id": f"new-{len(provisioned)}", "ssh_port": 22010 + len(provisioned)}
    ))

    # Pending share with explicit 96 GB succeeds when approved under 96 GB cap
    pending1 = containers.apply_container(ContainerApplyRequest(gpu_ids=[1], mem_limit_gb=96), user=user, db=db)
    assert pending1.pending_share_approval is True
    assert pending1.container.mem_limit_gb == 96
    containers.approve_share(pending1.container.id, user=other, db=db)
    assert provisioned == [96]
    assert db.get(ContainerModel, pending1.container.id).mem_limit_gb == 96

    # Pending share with explicit 96 GB is rejected at approval time if admin lowered cap to 48 GB
    pending2 = containers.apply_container(ContainerApplyRequest(gpu_ids=[1], mem_limit_gb=96), user=user, db=db)
    user.max_memory_gb = 48
    db.commit()
    with pytest.raises(HTTPException) as exc:
        containers.approve_share(pending2.container.id, user=other, db=db)
    assert exc.value.status_code == 400 and "个人上限（48 GB）" in exc.value.detail
    assert db.get(ContainerModel, pending2.container.id).status == "pending_share_approval"

    # Pending share with omitted mem_limit_gb adapts to lowered cap (16 GB) at approval time
    pending3 = containers.apply_container(ContainerApplyRequest(gpu_ids=[1]), user=user, db=db)
    user.max_memory_gb = 16
    db.commit()
    containers.approve_share(pending3.container.id, user=other, db=db)
    assert provisioned == [96, 16]
    assert db.get(ContainerModel, pending3.container.id).mem_limit_gb == 16


def test_remote_share_respects_memory_quota_on_submit_and_reconcile(master_share):
    client, db, _, remote = master_share
    user = db.get(UserModel, 1)
    user.max_memory_gb = 64
    db.commit()

    # Over-limit request rejected immediately
    bad = client.post("/api/containers/apply", json={
        "placement_mode": "specific", "node_id": "worker-1", "gpu_ids": [0], "lease_days": 1, "mem_limit_gb": 65,
    }, headers=user_headers("applicant"))
    assert bad.status_code == 400 and "个人上限（64 GB）" in bad.json()["detail"]

    # Within-limit request forwards chosen memory to worker
    ok = client.post("/api/containers/apply", json={
        "placement_mode": "specific", "node_id": "worker-1", "gpu_ids": [0], "lease_days": 1, "mem_limit_gb": 64,
    }, headers=user_headers("applicant"))
    assert ok.status_code == 200
    assert remote["body"]["mem_limit_gb"] == 64

    # Lowering user's cap below 64 GB blocks remote share provisioning on reconcile
    remote["state"] = "approved"
    user.max_memory_gb = 32
    db.commit()
    containers._reconcile_remote_shares(db, user.id)
    assert remote["calls"] == 0

    # Raising cap back to 64 GB allows provisioning and persists mem_limit_gb
    user.max_memory_gb = 64
    db.commit()
    containers._reconcile_remote_shares(db, user.id)
    assert remote["calls"] == 1
    row = db.query(ContainerModel).one()
    assert row.status == "running" and row.mem_limit_gb == 64


def test_gpu_merge_respects_memory_cap_explicit_request_and_rollback(state, monkeypatch):
    db, user, _, target = state
    user.max_gpus_per_user = 4
    user.max_memory_gb = 48
    target.mem_limit_gb = 32
    db.commit()

    seen = []
    monkeypatch.setattr(containers, "_merge_action", lambda node, action, old_id, data: (
        seen.append((action, data.get("mem_limit_gb"))) or ({"container_id": f"new-{len(seen)}"} if action == "merge" else None)
    ))

    # Default merge of 2nd GPU (global 2*32=64) is capped at user's 48 GB
    res = containers.apply_container(ContainerApplyRequest(target_container_id=target.id, gpu_ids=[1]), user=user, db=db)
    assert res.container.mem_limit_gb == 48
    assert target.mem_limit_gb == 48
    assert seen[0] == ("merge", 48)

    # Explicit request above personal cap is rejected before mutating target
    with pytest.raises(HTTPException) as exc:
        containers.apply_container(ContainerApplyRequest(target_container_id=target.id, gpu_ids=[2], mem_limit_gb=64), user=user, db=db)
    assert exc.value.status_code == 400 and "个人上限（48 GB）" in exc.value.detail
    assert target.status == "running" and target.mem_limit_gb == 48

    # Raise personal cap to 128 GB and explicitly request 100 GB on merge
    user.max_memory_gb = 128
    db.commit()
    res = containers.apply_container(ContainerApplyRequest(target_container_id=target.id, gpu_ids=[2], mem_limit_gb=100), user=user, db=db)
    assert res.container.mem_limit_gb == 100
    assert target.mem_limit_gb == 100

    # Failed merge rolls back mem_limit_gb to previous value
    def failing_merge(node, action, old_id, data):
        if action == "merge":
            raise RuntimeError("boom")
        return None

    monkeypatch.setattr(containers, "_merge_action", failing_merge)
    with pytest.raises(HTTPException) as exc:
        containers.apply_container(ContainerApplyRequest(target_container_id=target.id, gpu_ids=[3], mem_limit_gb=120), user=user, db=db)
    assert exc.value.status_code == 500
    db.refresh(target)
    assert target.status == "running" and target.mem_limit_gb == 100


def test_docker_merge_applies_exact_mem_limit_and_shrink_preserves_memory(monkeypatch):
    created_calls = []

    class FakeContainer:
        def __init__(self, name, cid, labels, memory_bytes):
            self.name = name
            self.id = cid
            self.status = "running"
            self.attrs = {
                "Config": {"Labels": labels, "Env": ["SSH_PASSWORD=secret"]},
                "HostConfig": {
                    "NetworkMode": "bridge",
                    "Memory": memory_bytes,
                    "MemorySwap": memory_bytes * 2,
                    "PortBindings": {"22/tcp": [{"HostPort": "22001"}]},
                },
                "Mounts": [{"Destination": "/workspace", "Source": "/users/tester", "RW": True, "Type": "bind"}],
            }

        def reload(self):
            pass

        def stop(self):
            self.status = "exited"

        def start(self):
            self.status = "running"

        def rename(self, new_name):
            self.name = new_name

        def commit(self, **_):
            return SimpleNamespace(id="img-1", attrs={"Config": {"Env": ["SSH_PASSWORD="]}})

    class FakeContainers:
        def __init__(self, items):
            self.items = items

        def get(self, key):
            for item in self.items:
                if item.id == key or item.name == key:
                    return item
            from docker.errors import NotFound
            raise NotFound("missing")

        def create(self, image_id, **kwargs):
            created_calls.append(kwargs)
            item = FakeContainer(kwargs["name"], "new", kwargs["labels"], kwargs["mem_limit"])
            self.items.append(item)
            return item

    old = FakeContainer("labgpu-tester", "old", {
        "compute-graveyard.managed": "true", "compute-graveyard.username": "tester", "compute-graveyard.gpu_ids": "0",
    }, 64 * 1024**3)
    client = SimpleNamespace(containers=FakeContainers([old]), images=SimpleNamespace(remove=lambda *_: None))
    monkeypatch.setattr(docker_service, "USER_DATA_BASE", "/users")
    monkeypatch.setattr(docker_service, "get_docker_client", lambda: client)

    # Non-shrink merge applies exact requested mem_limit_gb (e.g. 32 GB even if old was 64 GB)
    pw_hash = hashlib.sha256(b"secret").hexdigest()
    assert docker_service.merge_container_gpus("old", "labgpu-tester", "tester", [0], [0, 1], 22001, {}, pw_hash, 32) == "new"
    assert created_calls[0]["mem_limit"] == 32 * 1024**3
    assert created_calls[0]["memswap_limit"] == 64 * 1024**3


def test_batch_jobs_are_not_constrained_by_interactive_user_memory_quota(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine)
    node = ComputeNodeModel(id=NODE_ID, name="Local", public_host="localhost", enabled=True, schedulable=True)
    user = UserModel(username="alice", hashed_password="x", role="user", approved=1, max_gpus_per_user=2, max_memory_gb=8)
    db.add_all([node, user, GpuModeModel(node_id=NODE_ID, gpu_index=0, mode="queued_batch")])
    db.commit()

    save_settings(db, replace(load_settings(db), batch_mem_gb_per_gpu=32))
    monkeypatch.setattr("app.batch_job_service.check_user_can_provision", lambda *a, **k: SimpleNamespace(allowed=True, scan_complete=True))
    monkeypatch.setattr("app.batch_job_service.local_inventory", lambda *_: {"gpus": [{"index": 0, "name": "A100"}], "containers": []})

    job = validate_and_create_batch_job(db, user, BatchJobCreateRequest(
        name="batch-1", gpu_count=1, script_mode="inline", inline_script="echo ok",
    ))
    assert job.mem_limit_gb == 32
    db.close()
    engine.dispose()
