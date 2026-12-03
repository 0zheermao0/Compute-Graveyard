"""排队式批量任务全链路测试：校验、FIFO 调度、防饥饿、排空等待、执行收尾清理、Worker 代理与工作区下载"""
import io
import json
import tarfile
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import admin as admin_api
from app.api import agent as agent_api
from app.api import batch_jobs as batch_jobs_api
from app.api import workspace as workspace_api
from app.auth import get_current_admin, get_current_user, get_current_user_or_personal
from app.batch_scheduler import recover_batch_jobs, tick_batch_jobs
from app.database import Base, _migrate_gpu_modes_and_batch_jobs, get_db
from app.database_models import (
    BatchJobModel,
    ComputeNodeModel,
    GpuModeModel,
    UserModel,
    UserNotificationModel,
)
from app.settings_service import SettingsValues, load_settings, save_settings


def _setup_batch_env(monkeypatch, tmp_path, *, role="standalone", node_id="local"):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    _migrate_gpu_modes_and_batch_jobs(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = Session()

    admin_user = UserModel(username="admin", hashed_password="x", role="admin", approved=1, disk_usage_scan_complete=True)
    alice = UserModel(username="alice", hashed_password="x", role="user", approved=1, max_gpus_per_user=2, disk_usage_scan_complete=True)
    bob = UserModel(username="bob", hashed_password="x", role="user", approved=1, max_gpus_per_user=2, disk_usage_scan_complete=True)
    db.add_all([admin_user, alice, bob])
    db.add(ComputeNodeModel(id=node_id, name="Local Node", base_url="", public_host="10.0.0.1", enabled=True, schedulable=True))
    db.add_all([
        GpuModeModel(node_id=node_id, gpu_index=0, mode="queued_batch"),
        GpuModeModel(node_id=node_id, gpu_index=1, mode="queued_batch"),
    ])
    db.commit()
    db.refresh(admin_user)
    db.refresh(alice)
    db.refresh(bob)

    user_base = tmp_path / "users"
    user_base.mkdir()
    (user_base / "alice").mkdir()
    (user_base / "bob").mkdir()

    import app.batch_docker as batch_docker
    import app.batch_job_service as batch_job_service
    import app.batch_scheduler as batch_scheduler
    import app.docker_service as docker_service
    import app.gpu_mode_service as gpu_mode_service
    import app.node_service as node_service
    import app.worker_share as worker_share

    monkeypatch.setattr(docker_service, "USER_DATA_BASE", user_base)
    monkeypatch.setattr(workspace_api, "USER_DATA_BASE", user_base)
    monkeypatch.setattr(worker_share, "USER_DATA_BASE", user_base)
    for mod in (admin_api, agent_api, batch_jobs_api, batch_job_service, batch_scheduler, gpu_mode_service, node_service, worker_share):
        if hasattr(mod, "NODE_ROLE"):
            monkeypatch.setattr(mod, "NODE_ROLE", role)
        if hasattr(mod, "NODE_ID"):
            monkeypatch.setattr(mod, "NODE_ID", node_id)

    monkeypatch.setattr(batch_job_service, "check_user_can_provision", lambda db, u, commit=True: type("Q", (), {"allowed": True, "scan_complete": True})())
    monkeypatch.setattr(batch_scheduler, "check_user_can_provision", lambda db, u, commit=True: type("Q", (), {"allowed": True, "scan_complete": True})())

    fake_gpus = [
        {"index": 0, "name": "RTX 4090", "memory_used_mb": 0, "memory_total_mb": 24576, "memory_percent": 0.0, "temperature": 35, "utilization": 0},
        {"index": 1, "name": "RTX 4090", "memory_used_mb": 0, "memory_total_mb": 24576, "memory_percent": 0.0, "temperature": 35, "utilization": 0},
    ]
    monkeypatch.setattr(node_service, "get_gpu_info", lambda: fake_gpus)
    monkeypatch.setattr(node_service, "get_system_load", lambda: {"cpu_percent": 5.0, "memory_used_gb": 4.0, "memory_total_gb": 64.0, "memory_percent": 6.2, "disk_free_gb": 500.0, "disk_total_gb": 1000.0})

    state = {"user": alice}
    app = FastAPI()
    app.include_router(batch_jobs_api.router, prefix="/api/batch-jobs")
    app.include_router(admin_api.router, prefix="/api/admin")
    app.include_router(workspace_api.router, prefix="/api/workspace")
    app.include_router(agent_api.router, prefix="/api/agent/v1")

    def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_admin] = lambda: admin_user
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_current_user_or_personal] = lambda: state["user"]

    return TestClient(app), db, state, user_base, admin_user, alice, bob


def test_batch_job_validation_rules(monkeypatch, tmp_path):
    client, db, state, user_base, _, alice, _ = _setup_batch_env(monkeypatch, tmp_path)
    monkeypatch.setattr("app.node_service.list_managed_containers", lambda: [])

    # 1. 不在白名单的镜像被拒绝
    r = client.post("/api/batch-jobs", json={
        "name": "bad-img",
        "image": "evil/image:latest",
        "script_mode": "inline",
        "inline_script": "echo hi",
        "gpu_count": 1,
    })
    assert r.status_code == 400
    assert "白名单" in r.json()["detail"]

    # 2. 管理员配置通配白名单后允许匹配镜像
    cur = load_settings(db)
    save_settings(db, SettingsValues(**{**cur.__dict__, "batch_allowed_images": "pytorch/pytorch:2.*"}))
    r_ok_img = client.post("/api/batch-jobs", json={
        "name": "good-img",
        "image": "pytorch/pytorch:2.4-cuda12",
        "script_mode": "inline",
        "inline_script": "echo hi",
        "gpu_count": 1,
    })
    assert r_ok_img.status_code == 201

    # 3. 禁止危险环境变量
    r_env = client.post("/api/batch-jobs", json={
        "name": "bad-env",
        "script_mode": "inline",
        "inline_script": "echo hi",
        "env_vars": {"LD_PRELOAD": "/tmp/x.so"},
        "gpu_count": 1,
    })
    assert r_env.status_code == 400
    assert "受保护" in r_env.json()["detail"]

    # 4. 禁止路径穿越 output_dir & 系统路径 extract_paths
    r_out = client.post("/api/batch-jobs", json={
        "name": "bad-out",
        "script_mode": "inline",
        "inline_script": "echo hi",
        "output_dir": "../escape",
        "gpu_count": 1,
    })
    assert r_out.status_code == 400

    r_ext = client.post("/api/batch-jobs", json={
        "name": "bad-ext",
        "script_mode": "inline",
        "inline_script": "echo hi",
        "extract_paths": ["/etc/passwd"],
        "gpu_count": 1,
    })
    assert r_ext.status_code == 400

    # 5. workspace_path 不存在时报错，创建后通过
    r_missing = client.post("/api/batch-jobs", json={
        "name": "missing-script",
        "script_mode": "workspace_path",
        "script_path": "exp/train.py",
        "placement_mode": "local",
        "gpu_count": 1,
    })
    assert r_missing.status_code == 400
    assert "不存在" in r_missing.json()["detail"]

    (user_base / "alice" / "exp").mkdir()
    (user_base / "alice" / "exp" / "train.py").write_text("print('ok')\n", encoding="utf-8")
    r_ws_ok = client.post("/api/batch-jobs", json={
        "name": "valid-script",
        "script_mode": "workspace_path",
        "script_path": "exp/train.py",
        "placement_mode": "local",
        "gpu_count": 1,
    })
    assert r_ws_ok.status_code == 201


def test_fifo_drain_non_starvation_lifecycle_cleanup_and_downloads(monkeypatch, tmp_path):
    client, db, state, user_base, _, alice, bob = _setup_batch_env(monkeypatch, tmp_path)

    # 模拟运行时容器与 Fake Docker 容器控制
    runtime_ssh = [
        {"container_id": "ssh-0", "name": "labgpu-old", "status": "running", "username": "bob", "gpu_ids": "0", "kind": "ssh", "ssh_port": 20001, "extra_ports": {}},
    ]
    fake_batch_containers: dict[str, dict] = {}

    def fake_list_managed():
        rows = list(runtime_ssh)
        for uid, c in fake_batch_containers.items():
            if not c["removed"]:
                rows.append({
                    "container_id": c["id"],
                    "name": c["name"],
                    "status": c["status"],
                    "username": c["username"],
                    "gpu_ids": c["gpu_ids"],
                    "kind": "batch_job",
                    "job_uid": uid,
                    "ssh_port": 0,
                    "extra_ports": {},
                })
        return rows

    monkeypatch.setattr("app.node_service.list_managed_containers", fake_list_managed)

    def fake_start(ws_root, spec):
        from app.batch_docker import prepare_job_workspace
        dirs = prepare_job_workspace(ws_root, spec)
        (dirs["logs_dir"] / "run.log").write_text("epoch 1 loss=0.12\nepoch 2 loss=0.04\n", encoding="utf-8")
        (dirs["artifacts_dir"] / "metrics.json").write_text('{"acc": 0.98}\n', encoding="utf-8")
        (dirs["artifacts_dir"] / "model.bin").write_bytes(b"\x00\x01\x02BINARY")
        uid = spec["job_uid"]
        cid = f"docker-{uid}"
        fake_batch_containers[uid] = {
            "id": cid,
            "name": spec["container_name"],
            "username": spec["username"],
            "gpu_ids": ",".join(map(str, spec["gpu_ids"])),
            "status": "running",
            "exit_code": None,
            "removed": False,
        }
        return {"container_id": cid, "container_name": spec["container_name"], "status": "running"}

    def fake_inspect(job_uid, container_id=None):
        c = fake_batch_containers.get(job_uid)
        if not c or c["removed"]:
            return {"exists": False, "container_id": container_id, "status": "missing", "running": False, "exit_code": None, "oom_killed": False}
        return {
            "exists": True,
            "container_id": c["id"],
            "status": c["status"],
            "running": c["status"] == "running",
            "exit_code": c["exit_code"],
            "oom_killed": False,
        }

    def fake_finalize(ws_root, job_meta, container_id=None, force_stop=False):
        from app.batch_docker import scan_artifacts_summary
        from app.workspace_paths import resolve_safe_path
        uid = job_meta["job_uid"]
        c = fake_batch_containers.get(uid)
        if c:
            if force_stop and c["status"] == "running":
                c["status"] = "exited"
                c["exit_code"] = 143
            c["removed"] = True
        out_root = resolve_safe_path(ws_root, job_meta["output_dir"], allow_root=False)
        summary = scan_artifacts_summary(out_root / "artifacts")
        (out_root / "job_manifest.json").write_text(json.dumps({**job_meta, "result_summary": summary}), encoding="utf-8")
        return {
            "cleaned": True,
            "exit_code": c["exit_code"] if c else 0,
            "oom_killed": False,
            "result_summary": summary,
        }

    monkeypatch.setattr("app.batch_scheduler.start_batch_container", fake_start)
    monkeypatch.setattr("app.batch_scheduler.inspect_batch_container", fake_inspect)
    monkeypatch.setattr("app.batch_scheduler.finalize_batch_container", fake_finalize)

    # 提交：任务 1 (Alice, 2 卡) 先入队，任务 2 (Bob, 1 卡) 后入队
    state["user"] = alice
    j1_res = client.post("/api/batch-jobs", json={"name": "two-gpu-train", "gpu_count": 2, "script_mode": "inline", "inline_script": "echo 2gpu"})
    assert j1_res.status_code == 201
    j1_id = j1_res.json()["id"]

    state["user"] = bob
    j2_res = client.post("/api/batch-jobs", json={"name": "one-gpu-eval", "gpu_count": 1, "script_mode": "inline", "inline_script": "echo 1gpu"})
    assert j2_res.status_code == 201
    j2_id = j2_res.json()["id"]

    # GPU 0 正被旧 SSH 排空中（仅 GPU 1 空闲）：按严格 FIFO 防饥饿，任务 1 等待 2 卡，任务 2 不能插队饿死任务 1
    tick_batch_jobs(db)
    assert db.get(BatchJobModel, j1_id).status == "queued"
    assert db.get(BatchJobModel, j2_id).status == "queued"

    # 旧 SSH 退出（排空完成）-> 任务 1 立即拿到 GPU 0,1 启动
    runtime_ssh.clear()
    tick_batch_jobs(db)
    j1 = db.get(BatchJobModel, j1_id)
    assert j1.status == "running"
    assert j1.assigned_gpu_ids == "0,1"
    assert db.get(BatchJobModel, j2_id).status == "queued"

    # Bob 查看集群队列能看到任务 1，但敏感脚本/环境变量已脱敏，且不能访问 Alice 任务详情
    q_list = client.get("/api/batch-jobs?scope=queue").json()
    alice_entry = next(item for item in q_list if item["id"] == j1_id)
    assert alice_entry["inline_script"] is None
    assert client.get(f"/api/batch-jobs/{j1_id}").status_code == 403

    # 模拟任务 1 运行成功退出 -> tick 收尾、写 manifest、强制清理容器、发通知，同时任务 2 顺位启动！
    fake_batch_containers[j1.job_uid]["status"] = "exited"
    fake_batch_containers[j1.job_uid]["exit_code"] = 0
    tick_batch_jobs(db)

    db.refresh(j1)
    assert j1.status == "succeeded"
    assert j1.exit_code == 0
    assert j1.container_cleaned is True
    assert j1.container_id is None
    assert fake_batch_containers[j1.job_uid]["removed"] is True
    assert db.query(UserNotificationModel).filter_by(user_id=alice.id, type="batch_job_succeeded", batch_job_id=j1.id).first() is not None

    j2 = db.get(BatchJobModel, j2_id)
    assert j2.status == "running"
    assert j2.assigned_gpu_ids == "0"

    # Alice 查看日志、产出列表、单文件下载与打包下载，以及工作区下载
    state["user"] = alice
    logs_res = client.get(f"/api/batch-jobs/{j1_id}/logs")
    assert logs_res.status_code == 200
    assert "loss=0.04" in logs_res.json()["content"]

    art_res = client.get(f"/api/batch-jobs/{j1_id}/artifacts")
    assert art_res.status_code == 200
    names = {item["name"] for item in art_res.json()["items"]}
    assert names == {"metrics.json", "model.bin"}

    dl_bin = client.get(f"/api/batch-jobs/{j1_id}/download?path=model.bin")
    assert dl_bin.status_code == 200
    assert dl_bin.content == b"\x00\x01\x02BINARY"

    dl_tar = client.get(f"/api/batch-jobs/{j1_id}/download")
    assert dl_tar.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(dl_tar.content), mode="r:gz") as tf:
        assert set(tf.getnames()) == {"metrics.json", "model.bin"}

    # 工作区下载（包含符号链接跳过与路径穿越拒绝）
    ws_out = user_base / "alice" / j1.output_dir / "artifacts"
    (ws_out / "evil_link").symlink_to("/etc/hosts")
    ws_dl_dir = client.get(f"/api/workspace/download?path={j1.output_dir}/artifacts")
    assert ws_dl_dir.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(ws_dl_dir.content), mode="r:gz") as tf:
        assert "evil_link" not in tf.getnames()
        assert "model.bin" in tf.getnames()

    ws_escape = client.get("/api/workspace/download?path=../bob")
    assert ws_escape.status_code == 400

    # 任务 2 超时自动停止并清理容器
    j2.started_at = datetime.now() - timedelta(seconds=j2.timeout_seconds + 30)
    db.commit()
    tick_batch_jobs(db)
    db.refresh(j2)
    assert j2.status == "timed_out"
    assert j2.container_cleaned is True
    assert fake_batch_containers[j2.job_uid]["removed"] is True


def test_cancel_and_crash_recovery(monkeypatch, tmp_path):
    client, db, state, user_base, _, alice, _ = _setup_batch_env(monkeypatch, tmp_path)
    monkeypatch.setattr("app.node_service.list_managed_containers", lambda: [])

    # 1. 取消排队中任务立即生效
    r = client.post("/api/batch-jobs", json={"name": "cancel-me", "gpu_count": 1, "script_mode": "inline", "inline_script": "sleep 10"})
    assert r.status_code == 201
    jid = r.json()["id"]
    c_res = client.post(f"/api/batch-jobs/{jid}/cancel")
    assert c_res.status_code == 200
    assert c_res.json()["status"] == "cancelled"
    assert c_res.json()["container_cleaned"] is True

    # 2. 崩溃恢复：卡在 starting 且容器已实际启动 -> 恢复为 running
    stuck = BatchJobModel(
        job_uid="bj-crash-001",
        name="stuck-starting",
        user_id=alice.id,
        username="alice",
        placement_mode="local",
        requested_node_id="local",
        assigned_node_id="local",
        assigned_node_name="Local Node",
        gpu_count=1,
        assigned_gpu_ids="0",
        mem_limit_gb=32,
        image="lab-image:latest",
        script_mode="inline",
        inline_script="echo ok",
        output_dir="batch_jobs/bj-crash-001",
        timeout_seconds=3600,
        status="starting",
        started_at=datetime.now(),
    )
    db.add(stuck)
    db.commit()
    monkeypatch.setattr(
        "app.batch_scheduler.inspect_batch_container",
        lambda uid, cid=None: {"exists": True, "container_id": "recovered-cid", "status": "running", "running": True, "exit_code": None, "oom_killed": False},
    )
    recover_batch_jobs(db)
    db.refresh(stuck)
    assert stuck.status == "running"
    assert stuck.container_id == "recovered-cid"


def test_worker_agent_batch_endpoints_and_isolation(monkeypatch, tmp_path):
    client, db, state, user_base, _, alice, _ = _setup_batch_env(monkeypatch, tmp_path, role="worker", node_id="worker-1")
    monkeypatch.setattr(agent_api, "AGENT_API_TOKEN", "worker-secret")
    monkeypatch.setattr("app.api.agent.list_managed_containers", lambda: [])

    headers = {"Authorization": "Bearer worker-secret"}
    # 准备 Worker 上 Master 命名空间内的脚本
    from app.worker_share import master_workspace
    ws = Path(master_workspace("alice"))
    (ws / "run.sh").write_text("echo ok\n", encoding="utf-8")

    r_chk = client.post("/api/agent/v1/workspace-check-file", json={"username": "alice", "path": "run.sh"}, headers=headers)
    assert r_chk.status_code == 200
    assert r_chk.json()["exists"] is True

    # 模拟启动、日志、结果浏览与下载（严格隔离在 .compute-graveyard-master/alice）
    import app.batch_docker as batch_docker
    monkeypatch.setattr(batch_docker, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(batch_docker, "ensure_batch_image", lambda image: None)
    def fake_worker_start(ws_root, spec, pull_if_missing=True):
        dirs = batch_docker.prepare_job_workspace(ws_root, spec)
        (dirs["logs_dir"] / "run.log").write_text("worker log line 1\n", encoding="utf-8")
        (dirs["artifacts_dir"] / "out.txt").write_text("worker output\n", encoding="utf-8")
        return {"container_id": "w-cid-1", "container_name": spec["container_name"], "status": "running"}

    monkeypatch.setattr(batch_docker, "start_batch_container", fake_worker_start)
    r_start = client.post("/api/agent/v1/batch-jobs", json={
        "job_id": 99,
        "job_uid": "bj-worker-99",
        "name": "worker-job",
        "username": "alice",
        "node_id": "worker-1",
        "gpu_ids": [0],
        "mem_limit_gb": 16,
        "image": "lab-image:latest",
        "script_mode": "workspace_path",
        "script_path": "run.sh",
        "output_dir": "batch_jobs/bj-worker-99",
    }, headers=headers)
    assert r_start.status_code == 200
    assert r_start.json()["container_id"] == "w-cid-1"

    r_logs = client.get("/api/agent/v1/batch-jobs/bj-worker-99/logs?username=alice&output_dir=batch_jobs/bj-worker-99", headers=headers)
    assert r_logs.status_code == 200
    assert "worker log line 1" in r_logs.json()["content"]

    r_art = client.get("/api/agent/v1/batch-jobs/bj-worker-99/artifacts?username=alice&output_dir=batch_jobs/bj-worker-99", headers=headers)
    assert r_art.status_code == 200
    assert [i["name"] for i in r_art.json()["items"]] == ["out.txt"]

    r_dl = client.get("/api/agent/v1/batch-jobs/bj-worker-99/download?username=alice&output_dir=batch_jobs/bj-worker-99&path=out.txt", headers=headers)
    assert r_dl.status_code == 200
    assert r_dl.content == b"worker output\n"


def test_security_hardening_symlinks_collisions_and_unconfirmed_cleanup(monkeypatch, tmp_path):
    client, db, state, user_base, _, alice, bob = _setup_batch_env(monkeypatch, tmp_path)
    monkeypatch.setattr("app.node_service.list_managed_containers", lambda: [])
    import app.batch_docker as batch_docker
    monkeypatch.setattr(batch_docker, "DATA_DIR", tmp_path / "data")

    # 1. extract_paths 规范化防绕过（//output, /./etc/passwd）
    for bad_path in ("//output", "/./output/x", "//etc/passwd", "/./proc/self"):
        res = client.post("/api/batch-jobs", json={
            "name": "bad-extract",
            "script_mode": "inline",
            "inline_script": "echo hi",
            "extract_paths": [bad_path],
            "gpu_count": 1,
        })
        assert res.status_code == 400, f"expected 400 for {bad_path}"

    # 2. conda_env 允许 /workspace/envs/... 拒绝 /etc/conda
    r_conda_bad = client.post("/api/batch-jobs", json={
        "name": "bad-conda",
        "conda_env": "/etc/conda",
        "script_mode": "inline",
        "inline_script": "echo hi",
        "gpu_count": 1,
    })
    assert r_conda_bad.status_code == 400

    r_conda_ok = client.post("/api/batch-jobs", json={
        "name": "ok-conda",
        "conda_env": "/workspace/envs/myenv",
        "output_dir": "custom_out",
        "script_mode": "inline",
        "inline_script": "echo hi",
        "gpu_count": 1,
    })
    assert r_conda_ok.status_code == 201
    first_id = r_conda_ok.json()["id"]

    # 3. 活跃任务禁止冲突/嵌套 output_dir
    for colliding in ("custom_out", "custom_out/sub"):
        r_col = client.post("/api/batch-jobs", json={
            "name": "collide",
            "output_dir": colliding,
            "script_mode": "inline",
            "inline_script": "echo hi",
            "gpu_count": 1,
        })
        assert r_col.status_code == 400
        assert "冲突" in r_col.json()["detail"]

    # 4. 排队中取消的任务不能通过 /download 创建目录且返回 404
    client.post(f"/api/batch-jobs/{first_id}/cancel")
    r_no_dl = client.get(f"/api/batch-jobs/{first_id}/download")
    assert r_no_dl.status_code == 404
    assert not (user_base / "alice" / "custom_out").exists()

    # 5. logs 符号链接跨用户读取防护 & output_dir 符号链接不阻塞容器清理
    victim_logs = user_base / "bob" / "secret_logs"
    victim_logs.mkdir(parents=True)
    (victim_logs / "run.log").write_text("TOP SECRET BOB LOG\n", encoding="utf-8")

    alice_job_dir = user_base / "alice" / "symlink_job"
    alice_job_dir.mkdir(parents=True)
    (alice_job_dir / "logs").symlink_to(victim_logs)

    try:
        batch_docker.read_batch_logs(user_base / "alice", "symlink_job")
        assert False, "should reject symlinked logs dir"
    except ValueError:
        pass

    # 即使整个 output_dir 被替换为符号链接，finalize_batch_container 仍必须先移除 Docker 容器！
    (user_base / "alice" / "evil_out").symlink_to(user_base / "bob")
    removed_flag = {"removed": False, "stopped": False}

    class FakeContainer:
        id = "cid-evil"
        name = "labbatch-alice-bj-evil"
        status = "running"
        attrs = {"State": {"ExitCode": 137, "OOMKilled": False}}

        def reload(self):
            pass

        def stop(self, timeout=15):
            removed_flag["stopped"] = True
            self.status = "exited"

        def logs(self, **kwargs):
            return b"fallback docker log"

        def remove(self, force=True):
            removed_flag["removed"] = True

    class FakeClient:
        class containers:
            @staticmethod
            def get(cid):
                return FakeContainer()

            @staticmethod
            def list(**kwargs):
                return [FakeContainer()]

    monkeypatch.setattr(batch_docker, "get_docker_client", lambda: FakeClient())
    runner_dir = batch_docker._runtime_runner_dir("bj-evil")
    assert str(user_base) not in str(runner_dir)
    fin = batch_docker.finalize_batch_container(
        user_base / "alice",
        {"job_uid": "bj-evil", "output_dir": "evil_out"},
        container_id="cid-evil",
        force_stop=True,
    )
    assert fin["cleaned"] is True
    assert removed_flag["stopped"] is True
    assert removed_flag["removed"] is True
    assert not runner_dir.exists()


