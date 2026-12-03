"""Third-tier boundaries and action restrictions, including delayed approvals."""
# ruff: noqa: F811
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from app.api import containers, leases
from app.database_models import ContainerModel, UserModel
from app.models import ContainerApplyRequest, LeaseRenewRequest
from app.reputation_service import record_event
from app.settings_service import load_settings, save_settings
from test_gpu_merge import state  # noqa: F401
from test_worker_share import master_share, user_headers  # noqa: F401


def set_score(db, user, score):
    record_event(db, user.id, f"score-{score}", "custom", score=score)
    db.commit()


@pytest.mark.parametrize("score,blocked", [(20, False), (21, True)])
def test_gpu_renew_boundary(state, score, blocked):
    db, user, _, target = state
    target.expires_at = datetime.now() + timedelta(hours=1)
    set_score(db, user, score)
    before = target.expires_at
    if blocked:
        with pytest.raises(HTTPException, match="GPU 续租"):
            leases.renew_lease(target.id, LeaseRenewRequest(lease_days=1), user=user, db=db)
        assert target.expires_at == before
    else:
        leases.renew_lease(target.id, LeaseRenewRequest(lease_days=1), user=user, db=db)
        assert target.expires_at > before


def test_tier3_idle_apply_and_cpu_unaffected(state, monkeypatch):
    db, user, _, target = state
    set_score(db, user, 21)
    monkeypatch.setattr(containers, "provision_on_node", lambda *args: {"container_id": "created", "ssh_port": 23000})
    with pytest.raises(HTTPException, match="1~1"):
        containers.apply_container(ContainerApplyRequest(gpu_ids=[1], lease_days=2), user=user, db=db)
    result = containers.apply_container(ContainerApplyRequest(gpu_ids=[1], lease_days=1), user=user, db=db)
    assert result.container.status == "running"
    target.gpu_ids = ""
    target.expires_at = datetime.now() + timedelta(hours=1)
    db.commit()
    leases.renew_lease(target.id, LeaseRenewRequest(lease_days=7), user=user, db=db)
    assert target.expires_at > datetime.now() + timedelta(days=7)


@pytest.mark.parametrize("merge", [False, True])
def test_local_share_and_delayed_approval_blocked(state, merge):
    db, user, other, target = state
    target.expires_at = datetime.now() + timedelta(hours=12)
    db.add(ContainerModel(container_id="occupier", name="occupier", user_id=other.id,
        node_id="local", gpu_ids="1", ssh_port=22002, status="running",
        expires_at=datetime.now() + timedelta(days=2)))
    db.commit()
    req = ContainerApplyRequest(gpu_ids=[1], lease_days=1, target_container_id=target.id if merge else None)
    set_score(db, user, 20)
    pending = containers.apply_container(req, user=user, db=db).container
    set_score(db, user, 21)
    with pytest.raises(HTTPException):
        containers.approve_share(pending.id, user=other, db=db)
    assert db.get(ContainerModel, pending.id).status != "running"
    with pytest.raises(HTTPException, match="共用申请"):
        containers.apply_container(req, user=user, db=db)


def test_remote_share_and_delayed_approval_blocked(master_share):
    client, db, _, remote = master_share
    user = db.get(UserModel, 1)
    req = {"placement_mode": "specific", "node_id": "worker-1", "gpu_ids": [0], "lease_days": 1}
    set_score(db, user, 20)
    assert client.post("/api/containers/apply", json=req, headers=user_headers("applicant")).status_code == 200
    set_score(db, user, 21)
    response = client.post("/api/containers/apply", json=req, headers=user_headers("applicant"))
    assert response.status_code == 400
    assert "共用申请" in response.json()["detail"]
    remote["state"] = "approved"
    containers._reconcile_remote_shares(db, user.id)
    assert remote["calls"] == 0
    set_score(db, user, 0)
    containers._reconcile_remote_shares(db, user.id)
    assert remote["calls"] == 1


def test_custom_tier3_threshold_and_days(state):
    db, user, _, _ = state
    save_settings(db, replace(load_settings(db), reputation_tier3_threshold=30, reputation_tier3_max_days=2))
    set_score(db, user, 30)
    assert containers.application_policy(user=user, db=db)["gpu_share_allowed"] is True
    set_score(db, user, 31)
    policy = containers.application_policy(user=user, db=db)
    assert policy["gpu_max_lease_days"] == 2
    assert policy["gpu_share_allowed"] is False
    assert policy["gpu_renew_allowed"] is False
