"""用户组管理、月度 GPU 时配额、每日签到与排队任务奖励全链路测试"""
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import admin as admin_api
from app.api import containers as containers_api
from app.api import gpu_hours as gpu_hours_api
from app.api import leases as leases_api
from app.auth import get_current_admin, get_current_user, get_current_user_or_personal
from app.batch_scheduler import _finalize_job
from app.container_lifecycle import RemovalResult, remove_container_record
from app.database import Base, _migrate_user_groups_and_gpu_hours, get_db
from app.database_models import (
    BatchJobModel,
    ComputeNodeModel,
    ContainerModel,
    GpuHourRewardModel,
    GpuHourUsageSegmentModel,
    UserGroupModel,
    UserModel,
    UserNotificationModel,
)
from app.gpu_hours_service import (
    close_container_gpu_segment,
    get_user_gpu_hours_summary,
    maybe_award_batch_job_gpu_hours,
    open_container_gpu_segment,
    perform_daily_checkin,
    resize_container_gpu_segment,
)
from app.models import ContainerApplyRequest, LeaseRenewRequest
from app.scheduler import _mark_stopped_if_running
from app.settings_service import load_settings, save_settings


def _build_env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _set_fk(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    _migrate_user_groups_and_gpu_hours(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = Session()

    admin_user = UserModel(
        username="admin",
        hashed_password="x",
        role="admin",
        approved=1,
        max_gpus_per_user=4,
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
    db.add(
        ComputeNodeModel(
            id="local",
            name="Local Node",
            base_url="",
            public_host="10.0.0.1",
            enabled=True,
            schedulable=True,
        )
    )
    db.commit()
    db.refresh(admin_user)
    db.refresh(alice)
    db.refresh(bob)

    fake_inventory = {
        "gpus": [
            {"index": 0, "name": "RTX 4090", "memory_used_mb": 0, "memory_total_mb": 24576, "memory_percent": 0.0},
            {"index": 1, "name": "RTX 4090", "memory_used_mb": 0, "memory_total_mb": 24576, "memory_percent": 0.0},
        ],
        "containers": [],
    }
    monkeypatch.setattr(containers_api, "get_setting", lambda k, d="": d)
    monkeypatch.setattr(
        containers_api,
        "check_user_can_provision",
        lambda db, u, commit=True: type("Q", (), {"allowed": True, "scan_complete": True})(),
    )
    monkeypatch.setattr(
        containers_api,
        "select_node",
        lambda db, *args, **kwargs: (db.get(ComputeNodeModel, "local"), fake_inventory),
    )
    counter = {"n": 0}

    def fake_provision(node, name, username, gpu_ids, mem_limit_gb):
        counter["n"] += 1
        return {
            "container_id": f"docker-{counter['n']}",
            "ssh_port": 22000 + counter["n"],
            "ssh_password": "secret",
            "extra_ports": {},
        }

    monkeypatch.setattr(containers_api, "provision_on_node", fake_provision)

    state = {"user": alice}
    app = FastAPI()
    app.include_router(admin_api.router, prefix="/api/admin")
    app.include_router(gpu_hours_api.router, prefix="/api/gpu-hours")
    app.include_router(containers_api.router, prefix="/api/containers")
    app.include_router(leases_api.router, prefix="/api/leases")

    def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_admin] = lambda: admin_user
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_current_user_or_personal] = lambda: state["user"]
    client = TestClient(app)
    return db, client, state, admin_user, alice, bob


def test_migration_adds_group_id_and_seeds_running_gpu_containers_idempotently():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64))"))
        conn.execute(
            text(
                "CREATE TABLE containers (id INTEGER PRIMARY KEY, user_id INTEGER, name VARCHAR(128), "
                "gpu_ids VARCHAR(32), status VARCHAR(16))"
            )
        )
        conn.execute(text("INSERT INTO users (id, username) VALUES (1, 'alice')"))
        conn.execute(text("INSERT INTO containers (id, user_id, name, gpu_ids, status) VALUES (10, 1, 'gpu-run', '0,1', 'running')"))
        conn.execute(text("INSERT INTO containers (id, user_id, name, gpu_ids, status) VALUES (11, 1, 'cpu-run', '', 'running')"))
        conn.execute(text("INSERT INTO containers (id, user_id, name, gpu_ids, status) VALUES (12, 1, 'gpu-stop', '0', 'stopped')"))

    _migrate_user_groups_and_gpu_hours(engine)
    _migrate_user_groups_and_gpu_hours(engine)  # 幂等复跑

    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT container_id, gpu_count, ended_at FROM gpu_hour_usage_segments")
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == 10
        assert rows[0][1] == 2
        assert rows[0][2] is None


def test_user_group_crud_multi_select_and_delete_fallback(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)

    # 默认未分组用户应使用 700 GPU 时
    res = client.get("/api/gpu-hours/me")
    assert res.status_code == 200
    body = res.json()
    assert body["group_id"] is None
    assert body["base_quota_hours"] == 700.0
    assert body["remaining_hours"] == 700.0

    # 新建用户组并同时多选分配成员
    create_res = client.post(
        "/api/admin/user-groups",
        json={"name": "博士生组", "monthly_gpu_hours": 1200, "description": "高算力组", "user_ids": [alice.id, bob.id]},
    )
    assert create_res.status_code == 201
    group = create_res.json()
    assert group["name"] == "博士生组"
    assert group["monthly_gpu_hours"] == 1200
    assert group["member_ids"] == sorted([alice.id, bob.id])

    # 重名校验
    dup_res = client.post("/api/admin/user-groups", json={"name": "博士生组", "monthly_gpu_hours": 500})
    assert dup_res.status_code == 400

    # Alice 立即可见新用户组配额
    me_res = client.get("/api/gpu-hours/me")
    assert me_res.json()["group_name"] == "博士生组"
    assert me_res.json()["base_quota_hours"] == 1200.0

    # 修改用户组名称与配额，立即生效
    upd_res = client.put(f"/api/admin/user-groups/{group['id']}", json={"name": "博后组", "monthly_gpu_hours": 900})
    assert upd_res.status_code == 200
    assert client.get("/api/gpu-hours/me").json()["base_quota_hours"] == 900.0
    assert client.get("/api/gpu-hours/me").json()["group_name"] == "博后组"

    # 多选替换成员：仅保留 bob
    mem_res = client.put(f"/api/admin/user-groups/{group['id']}/members", json={"user_ids": [bob.id], "mode": "replace"})
    assert mem_res.status_code == 200
    assert mem_res.json()["member_ids"] == [bob.id]
    assert client.get("/api/gpu-hours/me").json()["group_id"] is None
    assert client.get("/api/gpu-hours/me").json()["base_quota_hours"] == 700.0

    # 批量接口把 alice 与 bob 全部加入组
    batch_res = client.post("/api/admin/users/batch-group", json={"user_ids": [alice.id, bob.id], "group_id": group["id"]})
    assert batch_res.status_code == 200
    assert batch_res.json()["updated_count"] == 2

    # 管理员列表应包含用户组与月 GPU 时摘要
    users_list = client.get("/api/admin/users").json()
    alice_row = next(u for u in users_list if u["id"] == alice.id)
    assert alice_row["group_name"] == "博后组"
    assert alice_row["gpu_hours_monthly_quota"] == 900.0

    # 删除用户组后，成员回退到默认 700
    del_res = client.delete(f"/api/admin/user-groups/{group['id']}")
    assert del_res.status_code == 200
    assert del_res.json()["unassigned_count"] == 2
    assert client.get("/api/gpu-hours/me").json()["group_id"] is None
    assert client.get("/api/gpu-hours/me").json()["base_quota_hours"] == 700.0


def test_usage_segments_month_rollover_merge_shrink_and_stop(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)

    # 创建一个跨月容器：2026-11-30 20:00 开始跑 2 卡，12-01 02:00 合并成 3 卡，12-01 04:00 停止
    c = ContainerModel(
        container_id="cid-1",
        name="labgpu-alice-test",
        user_id=alice.id,
        node_id="local",
        gpu_ids="0,1",
        ssh_port=22001,
        status="running",
        expires_at=datetime(2026, 12, 5, 0, 0, 0),
    )
    db.add(c)
    db.flush()
    open_container_gpu_segment(db, c, now=datetime(2026, 11, 30, 20, 0, 0))
    db.commit()

    # 11-30 23:00 查询：11 月已用 3h * 2卡 = 6 GPU时
    nov_summary = get_user_gpu_hours_summary(db, alice, now=datetime(2026, 11, 30, 23, 0, 0))
    assert nov_summary["month_key"] == "2026-11"
    assert nov_summary["used_hours"] == 6.0
    assert nov_summary["active_gpu_count"] == 2

    # 11 月签到奖励 5 小时，不应结转到 12 月
    db.add(
        GpuHourRewardModel(
            user_id=alice.id,
            month_key="2026-11",
            reward_date="2026-11-30",
            event_key=f"checkin-{alice.id}-2026-11-30",
            source="daily_checkin",
            amount_hours=5,
            reason="11月签到",
            created_at=datetime(2026, 11, 30, 10, 0, 0),
        )
    )
    db.commit()
    assert get_user_gpu_hours_summary(db, alice, now=datetime(2026, 11, 30, 23, 0, 0))["bonus_hours"] == 5.0

    # 12-01 02:00 合并扩卡到 3 张 GPU
    resize_container_gpu_segment(db, c, 3, now=datetime(2026, 12, 1, 2, 0, 0))
    db.commit()

    # 12-01 04:00 停止容器：12 月应计 (2h * 2卡) + (2h * 3卡) = 10.0 GPU时，且 11 月奖励不结转
    _mark_stopped_if_running(db, c.id, "expired", datetime(2026, 12, 1, 4, 0, 0))
    dec_summary = get_user_gpu_hours_summary(db, alice, now=datetime(2026, 12, 1, 10, 0, 0), include_ledger=True)
    assert dec_summary["month_key"] == "2026-12"
    assert dec_summary["bonus_hours"] == 0.0
    assert dec_summary["used_hours"] == 10.0
    assert dec_summary["active_gpu_count"] == 0
    assert len(dec_summary["recent_usage_segments"]) == 2

    # 容器被销毁删除后，12 月已消耗的 10.0 GPU时仍然保留
    c.container_id = "cid-1"
    db.commit()
    remove_container_record(
        db,
        c,
        "测试删除",
        now=datetime(2026, 12, 1, 11, 0, 0),
        docker_remover=lambda _: RemovalResult(success=True),
    )
    after_remove = get_user_gpu_hours_summary(db, alice, now=datetime(2026, 12, 1, 12, 0, 0))
    assert after_remove["used_hours"] == 10.0


def test_exhausted_blocks_gpu_apply_merge_and_renew_but_allows_cpu_and_admin(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)

    # 给 alice 分配 10 GPU 时用户组，并记录一段已消耗 10.5 GPU 时的使用记录
    grp = UserGroupModel(name="受限组", monthly_gpu_hours=10)
    db.add(grp)
    db.flush()
    alice.group_id = grp.id
    now = datetime.now()
    m_start = datetime(now.year, now.month, 1, 0, 0, 0)
    db.add(
        GpuHourUsageSegmentModel(
            user_id=alice.id,
            container_id=999,
            container_name="old-gpu",
            gpu_count=1,
            started_at=m_start,
            ended_at=m_start + timedelta(hours=10, minutes=30),
        )
    )
    # 同时给 alice 放一个正在运行且临期（<24h）的 GPU 容器与一个纯 CPU 容器
    running_gpu = ContainerModel(
        container_id="run-gpu",
        name="labgpu-alice-run",
        user_id=alice.id,
        node_id="local",
        gpu_ids="0",
        ssh_port=22100,
        status="running",
        expires_at=now + timedelta(hours=6),
    )
    running_cpu = ContainerModel(
        container_id="run-cpu",
        name="labcpu-alice-run",
        user_id=alice.id,
        node_id="local",
        gpu_ids="",
        ssh_port=22101,
        status="running",
        expires_at=now + timedelta(hours=6),
    )
    db.add_all([running_gpu, running_cpu])
    db.commit()

    # 确认 alice 已耗尽
    summary = get_user_gpu_hours_summary(db, alice)
    assert summary["exhausted"] is True
    assert summary["remaining_hours"] == 0.0
    assert containers_api.application_policy(user=alice, db=db)["gpu_renew_allowed"] is False

    # 1) 禁止申请新 GPU 容器
    with pytest.raises(HTTPException) as exc1:
        containers_api.apply_container(ContainerApplyRequest(gpu_ids=[1], lease_days=1), user=alice, db=db)
    assert exc1.value.status_code == 400
    assert "GPU 时配额已耗尽" in exc1.value.detail

    # 2) 禁止合并 GPU 到已有容器
    with pytest.raises(HTTPException) as exc2:
        containers_api.apply_container(
            ContainerApplyRequest(gpu_ids=[1], lease_days=1, target_container_id=running_gpu.id),
            user=alice,
            db=db,
        )
    assert exc2.value.status_code == 400
    assert "GPU 时配额已耗尽" in exc2.value.detail

    # 3) 禁止续租 GPU 容器
    with pytest.raises(HTTPException) as exc3:
        leases_api.renew_lease(running_gpu.id, LeaseRenewRequest(lease_days=1), user=alice, db=db)
    assert exc3.value.status_code == 400
    assert "GPU 时配额已耗尽" in exc3.value.detail

    # 4) 纯 CPU 容器申请与续租不受影响
    cpu_apply = containers_api.apply_container(ContainerApplyRequest(cpu_only=True, lease_days=1), user=alice, db=db)
    assert cpu_apply.container.status == "running"
    leases_api.renew_lease(running_cpu.id, LeaseRenewRequest(lease_days=1), user=alice, db=db)
    assert running_cpu.expires_at > now + timedelta(days=1)

    # 5) 管理员即使消耗超过 700 GPU 时，也豁免配额限制
    admin_user.group_id = grp.id
    db.add(
        GpuHourUsageSegmentModel(
            user_id=admin_user.id,
            container_id=998,
            container_name="admin-old",
            gpu_count=2,
            started_at=m_start,
            ended_at=m_start + timedelta(hours=50),
        )
    )
    db.commit()
    assert get_user_gpu_hours_summary(db, admin_user)["exempt"] is True
    assert get_user_gpu_hours_summary(db, admin_user)["exhausted"] is False
    admin_apply = containers_api.apply_container(ContainerApplyRequest(gpu_ids=[1], lease_days=1), user=admin_user, db=db)
    assert admin_apply.container.status == "running"

    # 6) Alice 每日签到后如果总配额大于已用量，则解除限制
    save_settings(db, replace(load_settings(db), daily_checkin_min_gpu_hours=2, daily_checkin_max_gpu_hours=2))
    chk = perform_daily_checkin(db, alice)
    assert chk["awarded_hours"] == 2
    assert chk["summary"]["exhausted"] is False
    leases_api.renew_lease(running_gpu.id, LeaseRenewRequest(lease_days=1), user=alice, db=db)
    assert running_gpu.expires_at > now + timedelta(days=1)


def test_daily_checkin_random_range_and_idempotency(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)

    # 调整签到范围为 3~5
    s = load_settings(db)
    save_settings(db, replace(s, daily_checkin_min_gpu_hours=3, daily_checkin_max_gpu_hours=5))

    res = client.post("/api/gpu-hours/checkin")
    assert res.status_code == 200
    data = res.json()
    assert 3 <= data["awarded_hours"] <= 5
    assert data["summary"]["checked_in_today"] is True
    assert data["summary"]["today_checkin_hours"] == data["awarded_hours"]
    assert data["summary"]["checkin_bonus_hours"] == float(data["awarded_hours"])

    # 同日重复签到返回 409
    dup = client.post("/api/gpu-hours/checkin")
    assert dup.status_code == 409

    # 次日允许再次签到
    tomorrow = datetime.now() + timedelta(days=1)
    next_res = perform_daily_checkin(db, alice, now=tomorrow)
    assert 3 <= next_res["awarded_hours"] <= 5

    # 非法范围（min > max）被设置校验拒绝
    with pytest.raises(ValueError):
        save_settings(db, replace(load_settings(db), daily_checkin_min_gpu_hours=8, daily_checkin_max_gpu_hours=3))


def test_batch_job_reward_anti_abuse_and_notification(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)
    save_settings(
        db,
        replace(
            load_settings(db),
            batch_job_reward_gpu_hours=3,
            batch_job_reward_min_runtime_seconds=60,
            batch_job_reward_daily_limit=2,
        ),
    )

    now = datetime.now()

    def make_job(uid_suffix: str, *, status: str, runtime_sec: int, gpu_count: int = 1):
        job = BatchJobModel(
            job_uid=f"bj-test-{uid_suffix}",
            name=f"exp-{uid_suffix}",
            user_id=alice.id,
            username=alice.username,
            gpu_count=gpu_count,
            image="lab-image:latest",
            output_dir=f"batch_jobs/{uid_suffix}",
            status=status,
            started_at=now - timedelta(seconds=runtime_sec),
            finished_at=now,
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job

    # 1) 失败/取消/超时不发奖励
    for st in ("failed", "cancelled", "timed_out"):
        j = make_job(st, status=st, runtime_sec=120)
        assert maybe_award_batch_job_gpu_hours(db, j, now=now) == 0

    # 2) 运行时长不足最短门槛（30s < 60s）不发奖励
    short_job = make_job("short", status="succeeded", runtime_sec=30)
    assert maybe_award_batch_job_gpu_hours(db, short_job, now=now) == 0

    # 3) 达标任务通过 _finalize_job 正常收尾：发放 +3 且通知包含奖励文案
    import app.batch_scheduler as batch_scheduler
    monkeypatch.setattr(batch_scheduler, "resolve_execution_workspace_root", lambda *a, **kw: "/tmp")
    monkeypatch.setattr(
        batch_scheduler,
        "finalize_batch_container",
        lambda *a, **kw: {"cleaned": True, "exit_code": 0, "oom_killed": False, "result_summary": {"file_count": 1}},
    )
    ok_job_1 = make_job("ok1", status="finalizing", runtime_sec=180)
    ok_job_1.finished_at = None
    db.commit()
    _finalize_job(db, ok_job_1, force_stop=False)
    db.refresh(ok_job_1)
    assert ok_job_1.status == "succeeded"
    assert get_user_gpu_hours_summary(db, alice)["batch_reward_hours"] == 3.0
    notif = db.query(UserNotificationModel).filter(UserNotificationModel.batch_job_id == ok_job_1.id).first()
    assert notif is not None
    assert "+3 GPU 时" in notif.message

    # 4) 同一任务重复调用幂等，不重复发奖
    assert maybe_award_batch_job_gpu_hours(db, ok_job_1, now=now) == 0

    # 5) 当日第 2 次达标任务发放成功，第 3 次触发每日上限（daily_limit=2）不再发放
    ok_job_2 = make_job("ok2", status="succeeded", runtime_sec=120)
    assert maybe_award_batch_job_gpu_hours(db, ok_job_2, now=now) == 3
    db.commit()
    ok_job_3 = make_job("ok3", status="succeeded", runtime_sec=120)
    assert maybe_award_batch_job_gpu_hours(db, ok_job_3, now=now) == 0
    db.commit()
    assert get_user_gpu_hours_summary(db, alice)["batch_reward_hours"] == 6.0


def test_delete_user_cleans_gpu_hour_records_under_foreign_keys(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)
    grp = UserGroupModel(name="临时组", monthly_gpu_hours=500)
    db.add(grp)
    db.flush()
    bob.group_id = grp.id
    db.add(
        GpuHourUsageSegmentModel(
            user_id=bob.id,
            container_id=None,
            container_name="bob-gpu",
            gpu_count=1,
            started_at=datetime.now() - timedelta(hours=2),
            ended_at=datetime.now() - timedelta(hours=1),
        )
    )
    perform_daily_checkin(db, bob)

    res = client.delete(f"/api/admin/users/{bob.id}")
    assert res.status_code == 200
    assert db.get(UserModel, bob.id) is None
    assert db.query(GpuHourUsageSegmentModel).filter_by(user_id=bob.id).count() == 0
    assert db.query(GpuHourRewardModel).filter_by(user_id=bob.id).count() == 0


def test_delayed_local_share_approval_blocked_when_gpu_hours_exhausted(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)
    now = datetime.now()
    # Bob 占用 GPU 0
    db.add(
        ContainerModel(
            container_id="bob-gpu0",
            name="labgpu-bob-0",
            user_id=bob.id,
            node_id="local",
            gpu_ids="0",
            ssh_port=22200,
            status="running",
            expires_at=now + timedelta(days=2),
        )
    )
    grp = UserGroupModel(name="小配额组", monthly_gpu_hours=5)
    db.add(grp)
    db.flush()
    alice.group_id = grp.id
    db.commit()

    # Alice 尚有配额时发起共用申请
    apply_res = containers_api.apply_container(ContainerApplyRequest(gpu_ids=[0], lease_days=1), user=alice, db=db)
    assert apply_res.pending_share_approval is True
    pending_id = apply_res.container.id

    # 审批前 Alice 配额耗尽
    m_start = datetime(now.year, now.month, 1, 0, 0, 0)
    db.add(
        GpuHourUsageSegmentModel(
            user_id=alice.id,
            container_id=888,
            container_name="alice-old",
            gpu_count=1,
            started_at=m_start,
            ended_at=m_start + timedelta(hours=6),
        )
    )
    db.commit()

    # Bob 同意审批时应因申请人 GPU 时配额耗尽被拦截
    with pytest.raises(HTTPException) as exc:
        containers_api.approve_share(pending_id, user=bob, db=db)
    assert exc.value.status_code == 400
    assert "GPU 时配额已耗尽" in exc.value.detail
    assert db.get(ContainerModel, pending_id).status != "running"


def test_partial_settings_update_preserves_gpu_hour_policies(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)
    save_settings(
        db,
        replace(
            load_settings(db),
            default_monthly_gpu_hours=888,
            batch_job_reward_gpu_hours=4,
            batch_job_reward_min_runtime_seconds=120,
            batch_job_reward_daily_limit=3,
            daily_checkin_min_gpu_hours=2,
            daily_checkin_max_gpu_hours=8,
        ),
    )
    # 模拟旧客户端仅提交基础字段，不提交新增 GPU 时策略字段
    res = client.put(
        "/api/admin/settings",
        json={
            "cpu_mem_gb": 16,
            "gpu_mem_gb_per_gpu": 32,
            "max_gpu_sharing_users": 4,
            "idle_gpu_reclaim_enabled": True,
            "idle_gpu_util_threshold_percent": 5,
            "idle_gpu_memory_threshold_percent": 5,
            "idle_gpu_duration_hours": 24,
        },
    )
    assert res.status_code == 200
    updated = load_settings(db)
    assert updated.cpu_mem_gb == 16
    assert updated.default_monthly_gpu_hours == 888
    assert updated.batch_job_reward_gpu_hours == 4
    assert updated.batch_job_reward_min_runtime_seconds == 120
    assert updated.batch_job_reward_daily_limit == 3
    assert updated.daily_checkin_min_gpu_hours == 2
    assert updated.daily_checkin_max_gpu_hours == 8


def test_admin_manual_gpu_hours_override_and_monthly_adjustment(monkeypatch):
    db, client, state, admin_user, alice, bob = _build_env(monkeypatch)

    # 先给 alice 分配一个 500 GPU时的用户组
    grp = client.post(
        "/api/admin/user-groups",
        json={"name": "基础组", "monthly_gpu_hours": 500, "user_ids": [alice.id]},
    ).json()
    assert client.get("/api/gpu-hours/me").json()["base_quota_hours"] == 500.0
    assert client.get("/api/gpu-hours/me").json()["quota_source"] == "group"

    # 1) 管理员手动设置个人月配额覆盖为 1200 GPU时（覆盖用户组的 500）
    ov_res = client.put(
        f"/api/admin/users/{alice.id}/gpu-hours-quota",
        json={"monthly_gpu_hours_override": 1200},
    )
    assert ov_res.status_code == 200
    assert ov_res.json()["monthly_gpu_hours_override"] == 1200
    me = client.get("/api/gpu-hours/me").json()
    assert me["base_quota_hours"] == 1200.0
    assert me["total_quota_hours"] == 1200.0
    assert me["quota_source"] == "custom"
    assert me["group_name"] == "基础组"

    # 校验非法覆盖值被拒绝
    assert client.put(f"/api/admin/users/{alice.id}/gpu-hours-quota", json={"monthly_gpu_hours_override": -1}).status_code == 400
    assert client.put(f"/api/admin/users/{alice.id}/gpu-hours-quota", json={"monthly_gpu_hours_override": True}).status_code == 422

    # 2) 恢复跟随用户组（设为 null）
    reset_res = client.put(
        f"/api/admin/users/{alice.id}/gpu-hours-quota",
        json={"monthly_gpu_hours_override": None},
    )
    assert reset_res.status_code == 200
    me_reset = client.get("/api/gpu-hours/me").json()
    assert me_reset["monthly_gpu_hours_override"] is None
    assert me_reset["base_quota_hours"] == 500.0
    assert me_reset["quota_source"] == "group"

    # 3) 管理员本月临时增减（+50 与 -600）
    add_res = client.post(
        f"/api/admin/users/{alice.id}/gpu-hours-adjust",
        json={"delta_hours": 50, "reason": "论文实验临时增配"},
    )
    assert add_res.status_code == 200
    me_add = client.get("/api/gpu-hours/me?include_ledger=true").json()
    assert me_add["admin_adjust_hours"] == 50.0
    assert me_add["total_quota_hours"] == 550.0
    assert any(r["source"] == "admin_adjust" and r["amount_hours"] == 50 for r in me_add["recent_rewards"])

    # delta_hours = 0 被拒绝
    assert client.post(f"/api/admin/users/{alice.id}/gpu-hours-adjust", json={"delta_hours": 0}).status_code == 400

    # 扣减至耗尽并验证下限截断为 0
    sub_res = client.post(
        f"/api/admin/users/{alice.id}/gpu-hours-adjust",
        json={"delta_hours": -600, "reason": "回收临时配额"},
    )
    assert sub_res.status_code == 200
    me_sub = client.get("/api/gpu-hours/me").json()
    assert me_sub["admin_adjust_hours"] == -550.0
    assert me_sub["total_quota_hours"] == 0.0
    assert me_sub["remaining_hours"] == 0.0
    assert me_sub["exhausted"] is True

    # 管理员列表也应体现最新字段
    users_list = client.get("/api/admin/users").json()
    alice_row = next(u for u in users_list if u["id"] == alice.id)
    assert alice_row["group_id"] == grp["id"]
    assert alice_row["gpu_hours_exhausted"] is True
