"""重启后的资源盘点兼容无标签旧容器，并保持未知占用不可调度。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from docker.errors import DockerException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import docker_service, node_service
from app.api import dashboard
from app.database import Base
from app.database_models import ComputeNodeModel, ContainerModel, UserModel


def runtime(name="labgpu-alice-old", cid="docker-id", status="running", labels=None, device_ids=None):
    return SimpleNamespace(id=cid, name=name, status=status, attrs={
        "Config": {"Labels": labels},
        "HostConfig": {"DeviceRequests": [{"Capabilities": [["gpu"]],
                                               "DeviceIDs": device_ids or ["0", "1"]}]},
        "NetworkSettings": {"Ports": {"22/tcp": [{"HostPort": "20001"}]}},
    })


def setup_docker(monkeypatch, items):
    calls = []
    def listing(**kwargs):
        calls.append(kwargs)
        return items
    monkeypatch.setattr(docker_service, "get_docker_client", lambda: SimpleNamespace(
        containers=SimpleNamespace(list=listing)))
    return calls


def test_unlabeled_running_container_restores_gpu_occupancy(monkeypatch):
    calls = setup_docker(monkeypatch, [runtime(labels={"maintainer": "image-author"})])
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = UserModel(username="alice", hashed_password="x")
        db.add(user)
        db.flush()
        db.add(ContainerModel(container_id="docker-id", name="labgpu-alice-old", user_id=user.id,
                              node_id=node_service.NODE_ID, status="running", gpu_ids="0,1",
                              ssh_port=20001, expires_at=datetime.now() + timedelta(days=1)))
        db.commit()
        monkeypatch.setattr(node_service, "get_gpu_info", lambda: [{"index": 0}, {"index": 1}])
        monkeypatch.setattr(node_service, "get_system_load", lambda: {})
        inventory = node_service.local_inventory(db)
        assert inventory["containers"][0]["gpu_ids"] == "0,1"
        assert inventory["containers"][0]["username"] == "alice"
        assert len(inventory["owners"]) == 1
        assert "legacy_unlabeled" not in inventory["containers"][0]
        sharing = dashboard._node_gpu_sharing(inventory, inventory["owners"], node_service.NODE_ID,
                                               4, {"docker-id"})
        assert [row.occupant_count for row in sharing] == [1, 1]
        assert calls == [{"all": True}]
    engine.dispose()


@pytest.mark.parametrize("status", ["running", "exited"])
def test_orphan_legacy_container_is_never_claimed_by_name(monkeypatch, status):
    setup_docker(monkeypatch, [runtime(status=status)])
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        monkeypatch.setattr(node_service, "get_gpu_info", lambda: [{"index": 0}, {"index": 1}])
        monkeypatch.setattr(node_service, "get_system_load", lambda: {})
        inventory = node_service.local_inventory(db)
        assert inventory["owners"] == []
        sharing = dashboard._node_gpu_sharing(inventory, [], node_service.NODE_ID, 4)
        assert all(row.unknown_occupant_count == (1 if status == "running" else 0) for row in sharing)
        assert all(row.selectable == (status != "running") for row in sharing)
    engine.dispose()


def test_labelled_container_and_unrelated_cpu_container(monkeypatch):
    labelled = runtime(labels={"compute-graveyard.managed": "true",
                               "compute-graveyard.username": "alice",
                               "compute-graveyard.gpu_ids": "1"})
    unrelated = runtime(name="webserver", cid="unrelated")
    unrelated.attrs["HostConfig"]["DeviceRequests"] = []
    setup_docker(monkeypatch, [labelled, unrelated])
    rows = docker_service.list_managed_containers()
    assert len(rows) == 1
    assert rows[0]["gpu_ids"] == "1"
    assert rows[0]["username"] == "alice"
    assert "legacy_unlabeled" not in rows[0]


def test_all_gpu_request_is_not_reported_as_cpu(monkeypatch):
    container = runtime(name="external-gpu")
    container.attrs["HostConfig"]["DeviceRequests"][0].update(DeviceIDs=[], Count=-1)
    setup_docker(monkeypatch, [container])
    monkeypatch.setattr(docker_service, "get_gpu_info", lambda: [{"index": 0}, {"index": 1}])
    assert docker_service.list_managed_containers()[0]["gpu_ids"] == "0,1"


def test_legacy_cpu_container_has_no_gpu_occupancy(monkeypatch):
    container = runtime(name="labcpu-alice-old")
    container.attrs["HostConfig"]["DeviceRequests"] = []
    setup_docker(monkeypatch, [container])
    row = docker_service.list_managed_containers()[0]
    assert row["gpu_ids"] == ""
    assert row["legacy_unlabeled"] is True


def test_unresolved_gpu_identifier_fails_closed(monkeypatch):
    setup_docker(monkeypatch, [runtime(device_ids=["GPU-unknown"] )])
    with pytest.raises(RuntimeError, match="GPU 设备标识"):
        docker_service.list_managed_containers()


def test_manager_monitoring_all_gpus_is_excluded_from_inventory_and_scheduling(monkeypatch):
    manager = runtime(name="lab-gpu-manager", cid="manager", labels={
        "com.docker.compose.project": "labsys",
        "com.docker.compose.service": "lab-gpu-manager",
    })
    manager.attrs["HostConfig"]["DeviceRequests"][0].update(DeviceIDs=None, Count=-1)
    gpu_container = runtime(device_ids=["0"], labels={
        "compute-graveyard.managed": "true",
        "compute-graveyard.username": "alice",
        "compute-graveyard.gpu_ids": "0",
    })
    setup_docker(monkeypatch, [manager, gpu_container])
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = UserModel(username="alice", hashed_password="x")
        db.add(user)
        db.flush()
        node = ComputeNodeModel(id=node_service.NODE_ID, name="local")
        db.add(node)
        db.add(ContainerModel(container_id="docker-id", name="labgpu-alice-old", user_id=user.id,
                              node_id=node.id, status="running", gpu_ids="0", ssh_port=20001,
                              expires_at=datetime.now() + timedelta(days=1)))
        db.commit()
        monkeypatch.setattr(node_service, "get_gpu_info", lambda: [{"index": 0}, {"index": 1}])
        monkeypatch.setattr(node_service, "get_system_load", lambda: {})
        inventory = node_service.local_inventory(db)
        assert [row["container_id"] for row in inventory["containers"]] == ["docker-id"]
        sharing = dashboard._node_gpu_sharing(inventory, inventory["owners"], node.id, 4, {"docker-id"})
        assert [s.occupant_count for s in sharing] == [1, 0]
        assert all(s.selectable and not s.external_occupied and s.unknown_occupant_count == 0 for s in sharing)
        known = node_service._known_runtime_ids(db, node.id, inventory)
        assert known == {"docker-id"}
        assert node_service._inventory_occupied_gpu_ids(inventory, known) == set()
        monkeypatch.setattr(node_service, "inventory_for_node", lambda *args: inventory)
        for gpu_id in (0, 1):
            selected, _ = node_service.select_node(db, "local", None, [gpu_id], False,
                                                    applicant_id=user.id, max_share=4)
            assert selected.id == node.id
        # 同一 Worker 盘点可被 Master 验证并发起共用审批，不再混入管理服务。
        with Session(engine) as master_db:
            master_db.query(ContainerModel).delete()
            master_db.commit()
            assert node_service.worker_share_snapshot(master_db, node.id, inventory, [0]) == [
                {"container_id": "docker-id", "name": "labgpu-alice-old", "username": "alice", "gpu_ids": [0]}]
    engine.dispose()


def test_named_external_gpu_container_remains_blocked_and_is_identified(monkeypatch):
    setup_docker(monkeypatch, [runtime(name="xingqi", cid="external", device_ids=["0"])])
    inventory = {"containers": docker_service.list_managed_containers(), "gpus": [{"index": 0}, {"index": 1}]}
    sharing = dashboard._node_gpu_sharing(inventory, [], "local", 4, expose_external_names=True)
    assert dashboard._node_gpu_sharing(inventory, [], "remote", 4)[0].external_container_names == []
    assert sharing[0].external_occupied and not sharing[0].selectable
    assert sharing[0].external_container_names == ["xingqi"]
    assert sharing[0].unknown_occupant_count == 1
    assert sharing[1].selectable and sharing[1].external_container_names == []


def test_name_alone_cannot_exempt_a_gpu_container(monkeypatch):
    setup_docker(monkeypatch, [runtime(name="lab-gpu-manager", labels={"maintainer": "someone"})])
    assert len(docker_service.list_managed_containers()) == 1


def test_docker_unavailable_does_not_return_empty_inventory(monkeypatch):
    def unavailable():
        raise DockerException("daemon restarting")
    monkeypatch.setattr(docker_service, "get_docker_client", unavailable)
    with pytest.raises(RuntimeError, match="读取容器列表失败"):
        docker_service.list_managed_containers()
