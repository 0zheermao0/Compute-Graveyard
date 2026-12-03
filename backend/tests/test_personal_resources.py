from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import admin, containers, dashboard, personal
from app.auth import create_access_token
from app.config import NODE_ID
from app.database import Base, get_db
from app.database_models import ContainerModel, PersonalTokenModel, UserModel
from app.models import DashboardNode, GPUInfo, GPUSharingStatus


@pytest.fixture
def resource_api():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(UserModel(username="alice", hashed_password="x", approved=1, max_gpus_per_user=1))
        db.commit()
        app = FastAPI()
        app.include_router(personal.router, prefix="/api/personal")
        app.include_router(dashboard.router, prefix="/api/dashboard")
        app.include_router(containers.router, prefix="/api/containers")
        app.include_router(admin.router, prefix="/api/admin")
        app.dependency_overrides[get_db] = lambda: db
        with TestClient(app) as client:
            jwt = {"Authorization": f"Bearer {create_access_token({'sub': 'alice'})}"}
            token = client.post("/api/personal/tokens", headers=jwt, json={"name": "agent"}).json()["token"]
            yield client, db, jwt, {"Authorization": f"Bearer {token}"}
    engine.dispose()


def test_available_filters_occupancy_and_hides_other_users(resource_api, monkeypatch):
    client, db, jwt, bearer = resource_api
    nodes = [DashboardNode(
        node_id=NODE_ID, node_name="Local", online=True, schedulable=True,
        gpus=[GPUInfo(index=i, name="A100", utilization=0) for i in range(6)],
        gpu_sharing=[
            GPUSharingStatus(gpu_index=0, occupant_count=0, max_sharing=4, selectable=True),
            GPUSharingStatus(gpu_index=1, occupant_count=1, max_sharing=4, selectable=True),
            GPUSharingStatus(gpu_index=2, occupant_count=0, max_sharing=4, selectable=True, external_occupied=True),
            GPUSharingStatus(gpu_index=3, occupant_count=0, max_sharing=4, selectable=False),
            GPUSharingStatus(gpu_index=4, occupant_count=0, max_sharing=4, selectable=True, unknown_occupant_count=1),
            # GPU 5 has no trustworthy sharing status and must be excluded.
        ],
    )]
    nodes.extend([
        nodes[0].model_copy(update={"node_id": "offline", "online": False}),
        nodes[0].model_copy(update={"node_id": "disabled", "schedulable": False}),
        DashboardNode(node_id="cpu", node_name="CPU", online=True, schedulable=True),
    ])
    calls = []

    def snapshot(session, local_only=False):
        assert session is db
        calls.append(local_only)
        return SimpleNamespace(nodes=nodes, all_containers=[{"username": "bob", "ssh_password": "secret"}])

    monkeypatch.setattr(dashboard, "build_dashboard", snapshot)
    response = client.get("/api/dashboard/available?local_only=true", headers=bearer)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert calls == [True]
    assert [node["node_id"] for node in response.json()] == [NODE_ID, "cpu"]
    assert [gpu["index"] for gpu in response.json()[0]["gpus"]] == [0]
    assert response.json()[1]["gpus"] == []
    assert "secret" not in response.text and "bob" not in response.text
    assert set(response.json()[0]) == {"node_id", "node_name", "gpus", "system_load"}
    assert client.get("/api/dashboard/available", headers=jwt).json() == response.json()
    assert client.get("/api/dashboard", headers=bearer).status_code == 401
    assert client.get("/api/admin/users", headers=bearer).status_code == 401
    assert client.get("/api/containers/my", headers=bearer).status_code == 401


def test_token_apply_reuses_user_quotas_and_provisioning(resource_api, monkeypatch):
    client, db, jwt, bearer = resource_api
    monkeypatch.setattr(containers, "check_user_can_provision", lambda *_: SimpleNamespace(allowed=True))
    monkeypatch.setattr(containers, "get_setting", lambda key, default: default)
    monkeypatch.setattr(containers, "enforce_lease", lambda *args, **kwargs: None)
    monkeypatch.setattr(containers, "gpu_max_lease_days", lambda *_: 3)
    selected = []
    provisioned = []

    def select(session, mode, node_id, gpu_ids, cpu_only, **kwargs):
        selected.append((mode, node_id, gpu_ids, cpu_only, kwargs["applicant_id"]))
        return SimpleNamespace(id=NODE_ID, name="Local", public_host="192.0.2.1"), {}

    def provision(node, name, username, gpu_ids, memory):
        provisioned.append((node.id, username, gpu_ids))
        return {"container_id": "docker-1", "ssh_port": 2222, "ssh_password": "password"}

    monkeypatch.setattr(containers, "select_node", select)
    monkeypatch.setattr(containers, "provision_on_node", provision)
    assert client.get("/api/containers/application-policy", headers=bearer).json()["gpu_max_lease_days"] == 3
    body = {"placement_mode": "specific", "node_id": NODE_ID, "gpu_ids": [0], "lease_days": 1}
    response = client.post("/api/containers/apply", headers=bearer, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["pending_share_approval"] is False
    row = db.query(ContainerModel).one()
    user = db.query(UserModel).one()
    assert row.user_id == user.id and row.node_id == NODE_ID and row.gpu_ids == "0"
    assert selected == [("specific", NODE_ID, [0], False, user.id)]
    assert provisioned == [(NODE_ID, "alice", [0])]
    # The same per-user GPU quota applies to PAT and JWT calls.
    for headers in (bearer, jwt):
        denied = client.post("/api/containers/apply", headers=headers, json={**body, "gpu_ids": [1]})
        assert denied.status_code == 400 and "最多使用" in denied.json()["detail"]
    assert len(provisioned) == 1


@pytest.mark.parametrize("invalid", ["revoked", "expired", "unapproved"])
def test_invalid_token_rejected_on_all_resource_endpoints(resource_api, invalid):
    client, db, jwt, bearer = resource_api
    token = db.query(PersonalTokenModel).one()
    if invalid == "revoked":
        token.revoked_at = datetime.now()
    elif invalid == "expired":
        token.expires_at = datetime.now() - timedelta(seconds=1)
    else:
        db.query(UserModel).one().approved = 0
    db.commit()
    for path in ("/api/dashboard/available", "/api/containers/application-policy"):
        assert client.get(path, headers=bearer).status_code == 401
        assert client.get(path).status_code == 401
    body = {"placement_mode": "specific", "node_id": NODE_ID, "gpu_ids": [0], "lease_days": 1}
    assert client.post("/api/containers/apply", headers=bearer, json=body).status_code == 401
    assert client.post("/api/containers/apply", json=body).status_code == 401
    assert db.query(ContainerModel).count() == 0
