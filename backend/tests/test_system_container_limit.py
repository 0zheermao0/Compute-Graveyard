from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import admin, containers
from app.auth import get_current_admin, get_current_user_or_personal
from app.database import Base, get_db
from app.database_models import ContainerModel, UserModel
from app.settings_service import load_settings, save_settings, validate_settings


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(UserModel(username="alice", hashed_password="x", role="user", approved=1))
        session.commit()
        yield session
    engine.dispose()


def add_container(db, status="running", target=None, node="local"):
    index = db.query(ContainerModel).count()
    row = ContainerModel(name=f"container-{index}", container_id=f"docker-{index}",
                         user_id=1, node_id=node, ssh_port=20000 + index, status=status,
                         expires_at=datetime.now() + timedelta(days=1), target_container_id=target)
    db.add(row)
    db.commit()
    return row


def test_settings_default_persistence_and_legacy_update(db):
    assert load_settings(db).max_containers == 8
    app = FastAPI()
    app.include_router(admin.router, prefix="/admin")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_admin] = lambda: db.get(UserModel, 1)
    with TestClient(app) as client:
        payload = client.get("/admin/settings").json()
        payload["max_containers"] = 12
        assert client.put("/admin/settings", json=payload).json()["max_containers"] == 12
        db.expire_all()
        assert load_settings(db).max_containers == 12
        del payload["max_containers"]
        assert client.put("/admin/settings", json=payload).json()["max_containers"] == 12
        for invalid in (0, -1, 2**31, 1.5, True, "3"):
            response = client.put("/admin/settings", json={**payload, "max_containers": invalid})
            assert response.status_code in (400, 422)
        assert load_settings(db).max_containers == 12


@pytest.mark.parametrize("invalid", [0, -1, 2**31, 1.5, True])
def test_settings_validation(db, invalid):
    with pytest.raises(ValueError):
        validate_settings(replace(load_settings(db), max_containers=invalid))


def test_default_limit_blocks_cpu_and_gpu_before_provisioning(db, monkeypatch):
    for index in range(8):
        add_container(db, node="local" if index % 2 else "worker")
    app = FastAPI()
    app.include_router(containers.router, prefix="/containers")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user_or_personal] = lambda: db.get(UserModel, 1)
    def unexpected(*args, **kwargs):
        pytest.fail("Capacity must be checked before scheduling or provisioning")
    monkeypatch.setattr(containers, "select_node", unexpected)
    monkeypatch.setattr(containers, "provision_on_node", unexpected)
    with TestClient(app) as client:
        for payload in ({"cpu_only": True}, {"gpu_ids": [0]}):
            response = client.post("/containers/apply", json=payload)
            assert response.status_code == 400
            assert response.json()["detail"] == "系统资源紧张，请稍后再试"


@pytest.mark.parametrize("status", ["running", "stopped", "merging", "pending_share_approval", "provisioning", "share_uncertain"])
def test_counted_statuses_and_release(db, status):
    save_settings(db, replace(load_settings(db), max_containers=1))
    row = add_container(db, status=status)
    with pytest.raises(HTTPException):
        containers._require_container_capacity(db)
    containers._require_container_capacity(db, exclude_id=row.id)
    row.status = "removed"
    db.commit()
    containers._require_container_capacity(db)


def test_rejected_and_merge_requests_do_not_reserve_slots(db):
    save_settings(db, replace(load_settings(db), max_containers=2))
    target = add_container(db)
    add_container(db, status="share_rejected")
    add_container(db, status="pending_share_approval", target=target.id)
    containers._require_container_capacity(db)
    pending = add_container(db, status="pending_share_approval")
    containers._require_container_capacity(db, exclude_id=pending.id)
    save_settings(db, replace(load_settings(db), max_containers=1))
    with pytest.raises(HTTPException) as exc:
        containers._provision_running_container(db, pending, 1)
    assert exc.value.detail == "系统资源紧张，请稍后再试"
    assert not containers._remote_applicant_limits(db, pending, [0])
