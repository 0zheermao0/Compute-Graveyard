from datetime import datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import containers
from app.auth import create_access_token
from app.database import Base, get_db
from app.database_models import UserModel, UserNotificationModel


def test_read_all_is_authenticated_user_scoped_and_idempotent():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        alice = UserModel(username="alice", hashed_password="x", role="user")
        bob = UserModel(username="bob", hashed_password="x", role="user")
        db.add_all([alice, bob])
        db.commit()
        previous_read_at = datetime.now() - timedelta(days=1)
        events = [
            UserNotificationModel(
                user_id=user.id, event_key=key, type="gpu_idle_warning",
                title="提醒", message="提醒内容", read_at=read_at,
            )
            for user, key, read_at in [
                (alice, "first", None), (alice, "second", None),
                (alice, "already-read", previous_read_at), (bob, "other-user", None),
            ]
        ]
        db.add_all(events)
        db.commit()
        app = FastAPI()
        app.include_router(containers.router, prefix="/api/containers")
        app.dependency_overrides[get_db] = lambda: db
        headers = {"Authorization": f"Bearer {create_access_token({'sub': 'alice'})}"}
        with TestClient(app) as client:
            path = "/api/containers/notifications/read-all"
            assert client.post(path).status_code in (401, 403)
            assert all(event.read_at is None for event in [events[0], events[1], events[3]])
            response = client.post(path, headers=headers)
            assert response.status_code == 200
            assert response.json() == {"updated_count": 2}
            db.expire_all()
            assert events[0].read_at is not None
            assert events[1].read_at == events[0].read_at
            assert events[2].read_at == previous_read_at
            assert events[3].read_at is None
            first_read_at = events[0].read_at
            assert client.post(path, headers=headers).json() == {"updated_count": 0}
            db.expire_all()
            assert events[0].read_at == first_read_at
            assert client.get("/api/containers/notifications", headers=headers).json()["unread_count"] == 0
    engine.dispose()
