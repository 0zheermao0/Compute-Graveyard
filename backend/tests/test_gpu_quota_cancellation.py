import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import containers
from app.database_models import ContainerModel, UserNotificationModel
from app.models import ContainerApplyRequest
from app.remote_agent import RemoteAgentError
from test_gpu_merge import state  # Shared in-memory database and provisioning stubs.


def pending(db, user, other, name, gpu_ids="2", **kwargs):
    row = ContainerModel(
        name=name, user_id=user.id, node_id="local", gpu_ids=gpu_ids,
        ssh_port=0, status="pending_share_approval",
        expires_at=datetime.now() + timedelta(days=2),
        pending_share_json=json.dumps({"lease_days": 1, "approvers": [
            {"user_id": other.id, "approved": False},
        ]}), **kwargs,
    )
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize("mode", ["approval", "merge", "direct"])
def test_success_at_limit_closes_remaining_gpu_requests(state, monkeypatch, mode):
    db, user, other, target = state
    user.max_gpus_per_user = 2
    db.commit()
    approved = pending(db, user, other, "approved", "1",
                       target_container_id=target.id if mode == "merge" else None)
    remaining = pending(db, user, other, "remaining")
    cpu = pending(db, user, other, "cpu", "")
    unrelated = pending(db, other, user, "unrelated")
    monkeypatch.setattr(containers, "provision_on_node", lambda *a: {"container_id": "new", "ssh_port": 22003})
    monkeypatch.setattr(containers, "_merge_action", lambda node, action, old_id, data: {"container_id": "new"} if action == "merge" else None)
    if mode == "direct":
        monkeypatch.setattr(containers, "MAX_CONTAINERS_PER_USER", 10)
        containers.apply_container(ContainerApplyRequest(gpu_ids=[3]), user=user, db=db)
        assert approved.status == "removed"
    else:
        containers.approve_share(approved.id, user=other, db=db)
        assert approved.status == ("removed" if mode == "merge" else "running")
    assert remaining.status == "removed"
    assert remaining.pending_share_json is None
    assert remaining.removed_at is not None
    assert "限额" in remaining.removal_reason
    assert cpu.status == unrelated.status == "pending_share_approval"
    notification = db.query(UserNotificationModel).filter_by(event_key=f"gpu-quota-cancelled-{remaining.id}").one()
    assert notification.user_id == user.id
    with pytest.raises(HTTPException) as exc:
        containers.approve_share(remaining.id, user=other, db=db)
    assert exc.value.status_code == 404
    containers._close_pending_gpu_shares_at_limit(db, user.id)
    assert db.query(UserNotificationModel).filter_by(event_key=notification.event_key).count() == 1


def test_below_limit_and_failed_provision_keep_requests(state, monkeypatch):
    db, user, other, target = state
    user.max_gpus_per_user = 3
    db.commit()
    approved = pending(db, user, other, "approved", "1")
    remaining = pending(db, user, other, "remaining")
    monkeypatch.setattr(containers, "provision_on_node", lambda *a: {"container_id": "new", "ssh_port": 22003})
    containers.approve_share(approved.id, user=other, db=db)
    assert remaining.status == "pending_share_approval"

    def fail(*args):
        raise RuntimeError("provision failed")

    monkeypatch.setattr(containers, "provision_on_node", fail)
    with pytest.raises(HTTPException):
        containers.approve_share(remaining.id, user=other, db=db)
    assert remaining.status == "pending_share_approval"
    assert db.query(UserNotificationModel).count() == 0


def test_partial_approval_does_not_close_other_requests(state):
    db, user, other, target = state
    user.max_gpus_per_user = 2
    first = pending(db, user, other, "first", "1")
    remaining = pending(db, user, other, "remaining")
    payload = json.loads(first.pending_share_json)
    payload["approvers"].append({"user_id": user.id, "approved": False})
    first.pending_share_json = json.dumps(payload)
    db.commit()
    assert containers.approve_share(first.id, user=other, db=db)["message"] == "已记录您的同意"
    assert first.status == remaining.status == "pending_share_approval"
    assert db.query(UserNotificationModel).count() == 0


def test_remote_cancellation_retries_even_after_capacity_is_released(state, monkeypatch):
    db, user, other, target = state
    user.max_gpus_per_user = 1
    remote = pending(db, user, other, "remote")
    remote.pending_share_json = json.dumps({"request_id": "request-1", "occupancy": [], "gpu_ids": [2]})
    db.commit()
    calls = []

    class Agent:
        available = False

        def __init__(self, *args):
            pass

        def cancel_share(self, request_id):
            calls.append(request_id)
            if not self.available:
                raise RemoteAgentError("offline")
            return {"request_id": request_id, "state": "cancelled"}

    monkeypatch.setattr(containers, "RemoteAgentClient", Agent)
    containers._close_pending_gpu_shares_at_limit(db, user.id)
    assert remote.status == "pending_share_approval"
    assert json.loads(remote.pending_share_json)["quota_cancel_requested"] is True
    target.status = "stopped"
    db.commit()
    # Reconciliation must not try to provision a request with cancellation intent.
    containers._reconcile_remote_shares(db, user.id)
    Agent.available = True
    containers._reconcile_remote_shares(db, user.id)
    assert remote.status == "removed"
    assert calls == ["request-1"] * 3


def test_remote_success_closes_local_pending_and_preserves_inflight(state, monkeypatch):
    db, user, other, target = state
    user.max_gpus_per_user = 3
    db.commit()
    remaining = pending(db, user, other, "remaining")
    remote = pending(db, user, other, "remote-success", "1")
    remote.status = "provisioning"
    inflight = pending(db, user, other, "inflight", "3")
    inflight.status = "share_uncertain"
    db.commit()
    node = SimpleNamespace(public_host="localhost")
    payload = {"request_id": "request-1", "occupancy": [], "lease_days": 1}
    result = {**payload, "state": "provisioned", "ssh_password": "secret",
              "provision_result": {"container_id": "new", "ssh_port": 22003, "extra_ports": {}}}
    containers._finish_remote_share(db, remote, payload, node, result)
    assert remote.status == "running"
    assert remaining.status == "removed"
    assert inflight.status == "share_uncertain"
