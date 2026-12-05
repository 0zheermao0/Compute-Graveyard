import ipaddress
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.config import AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS, AGENT_MERGE_TIMEOUT_SECONDS, AGENT_REQUEST_TIMEOUT_SECONDS


class RemoteAgentError(RuntimeError):
    pass


def normalize_agent_base_url(value: str) -> str:
    raw = value.strip().rstrip("/")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Agent 地址格式无效") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Agent 地址必须是有效的 HTTP(S) 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("Agent 地址只能包含协议、主机和端口")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Agent 端口无效")
    hostname = parsed.hostname.lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise ValueError("远程 Agent 地址不能指向本机回环地址")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address and (address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified or address.is_reserved):
        raise ValueError("远程 Agent 地址不能使用回环、链路本地或保留地址")
    return raw


class RemoteAgentClient:
    def __init__(self, base_url: str, token: str, timeout: float = AGENT_REQUEST_TIMEOUT_SECONDS):
        try:
            self.base_url = normalize_agent_base_url(base_url)
        except ValueError as exc:
            raise RemoteAgentError(str(exc)) from exc
        if not token:
            raise RemoteAgentError("节点缺少 Agent 凭据")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, json: dict | None = None, timeout: float | None = None) -> Any:
        try:
            response = httpx.request(
                method,
                f"{self.base_url}/api/agent/v1{path}",
                headers={"Authorization": f"Bearer {self.token}"},
                json=json,
                timeout=self.timeout if timeout is None else timeout,
                follow_redirects=False,
            )
            response.raise_for_status()
            return response.json()
        except httpx.TimeoutException as exc:
            raise RemoteAgentError("节点 Agent 请求超时") from exc
        except httpx.HTTPStatusError as exc:
            raise RemoteAgentError(f"节点 Agent 返回 HTTP {exc.response.status_code}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise RemoteAgentError("节点 Agent 响应无效或连接失败") from exc

    def health(self) -> dict:
        return self._request("GET", "/health")

    def inventory(self) -> dict:
        return self._request("GET", "/inventory")

    def workspace_usage(self, username: str) -> dict:
        return self._request("GET", f"/workspace-usage/{quote(username, safe='')}")

    def workspace_data(self) -> dict:
        return self._request("GET", "/workspace-data")

    def owners_for_worker(self, node_id: str) -> dict:
        return self._request("GET", f"/owners/{quote(node_id, safe='')}")

    def list_containers(self) -> list[dict]:
        return self._request("GET", "/containers")

    def create_container(self, payload: dict) -> dict:
        return self._request("POST", "/containers", json=payload)

    def request_share(self, payload: dict) -> dict:
        return self._request("POST", "/share-requests", json=payload)

    def share_status(self, request_id: str) -> dict:
        return self._request("GET", f"/share-requests/{quote(request_id, safe='')}")

    def recover_share(self, request_id: str) -> dict:
        return self.share_status(request_id)

    def provision_share(self, request_id: str) -> dict:
        return self._request("POST", f"/share-requests/{quote(request_id, safe='')}/provision", timeout=AGENT_MERGE_TIMEOUT_SECONDS)

    def cancel_share(self, request_id: str) -> dict:
        return self._request("DELETE", f"/share-requests/{quote(request_id, safe='')}")

    def merge_container(self, container_id: str, payload: dict) -> dict:
        return self._request("POST", f"/containers/{quote(container_id, safe='')}/merge", json=payload, timeout=AGENT_MERGE_TIMEOUT_SECONDS)

    def shrink_container(self, container_id: str, payload: dict) -> dict:
        return self._request("POST", f"/containers/{quote(container_id, safe='')}/shrink", json=payload, timeout=AGENT_MERGE_TIMEOUT_SECONDS)

    def rollback_merge(self, container_id: str, payload: dict) -> dict:
        return self._request("POST", f"/containers/{quote(container_id, safe='')}/merge/rollback", json=payload, timeout=AGENT_MERGE_TIMEOUT_SECONDS)

    def finalize_merge(self, container_id: str, payload: dict) -> dict:
        return self._request("POST", f"/containers/{quote(container_id, safe='')}/merge/finalize", json=payload, timeout=AGENT_MERGE_TIMEOUT_SECONDS)

    def start_container(self, container_id: str) -> dict:
        return self._request("POST", f"/containers/{quote(container_id, safe='')}/start")

    def stop_container(self, container_id: str) -> dict:
        return self._request("POST", f"/containers/{quote(container_id, safe='')}/stop")

    def delete_container(self, container_id: str) -> dict:
        return self._request("DELETE", f"/containers/{quote(container_id, safe='')}")

    def set_gpu_mode(self, gpu_index: int, mode: str) -> dict:
        return self._request("PUT", f"/gpu-modes/{int(gpu_index)}", json={"mode": mode})

    def sync_gpu_modes(self, modes: dict[str, str]) -> dict:
        return self._request("PUT", "/gpu-modes", json={"modes": modes})

    def check_workspace_file(self, username: str, path: str) -> dict:
        return self._request("POST", "/workspace-check-file", json={"username": username, "path": path})

    def start_batch_job(self, payload: dict) -> dict:
        return self._request("POST", "/batch-jobs", json=payload, timeout=AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS)

    def batch_job_status(self, job_uid: str, container_id: str | None = None) -> dict:
        qs = f"?container_id={quote(container_id, safe='')}" if container_id else ""
        return self._request("GET", f"/batch-jobs/{quote(job_uid, safe='')}/status{qs}")

    def stop_batch_job(self, job_uid: str, container_id: str | None = None) -> dict:
        return self._request(
            "POST",
            f"/batch-jobs/{quote(job_uid, safe='')}/stop",
            json={"container_id": container_id} if container_id else {},
            timeout=max(self.timeout, 30.0),
        )

    def finalize_batch_job(self, job_uid: str, payload: dict) -> dict:
        return self._request(
            "POST",
            f"/batch-jobs/{quote(job_uid, safe='')}/finalize",
            json=payload,
            timeout=max(self.timeout, 60.0),
        )

    def batch_job_logs(self, job_uid: str, username: str, output_dir: str, tail: int = 300) -> dict:
        qs = f"?username={quote(username, safe='')}&output_dir={quote(output_dir, safe='')}&tail={int(tail)}"
        return self._request("GET", f"/batch-jobs/{quote(job_uid, safe='')}/logs{qs}")

    def batch_job_artifacts(self, job_uid: str, username: str, output_dir: str, subpath: str = "") -> dict:
        qs = f"?username={quote(username, safe='')}&output_dir={quote(output_dir, safe='')}&path={quote(subpath, safe='')}"
        return self._request("GET", f"/batch-jobs/{quote(job_uid, safe='')}/artifacts{qs}")

    def stream_batch_job_download(self, job_uid: str, username: str, output_dir: str, subpath: str = ""):
        """流式从远端 Worker 代理结果文件或 .tar.gz 归档，避免整包读入 Master 内存导致 OOM。"""
        qs = f"?username={quote(username, safe='')}&output_dir={quote(output_dir, safe='')}&path={quote(subpath, safe='')}"
        url = f"{self.base_url}/api/agent/v1/batch-jobs/{quote(job_uid, safe='')}/download{qs}"
        client = httpx.Client(timeout=AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS, follow_redirects=False)
        try:
            stream_ctx = client.stream("GET", url, headers={"Authorization": f"Bearer {self.token}"})
            response = stream_ctx.__enter__()
            if response.status_code >= 400:
                status = response.status_code
                stream_ctx.__exit__(None, None, None)
                client.close()
                raise RemoteAgentError(f"节点 Agent 下载返回 HTTP {status}")
        except RemoteAgentError:
            raise
        except httpx.TimeoutException as exc:
            client.close()
            raise RemoteAgentError("节点 Agent 下载结果超时") from exc
        except httpx.HTTPError as exc:
            client.close()
            raise RemoteAgentError("节点 Agent 下载连接失败") from exc

        media_type = response.headers.get("content-type", "application/octet-stream")
        disposition = response.headers.get("content-disposition", "")

        def _iter_chunks():
            try:
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if chunk:
                        yield chunk
            finally:
                try:
                    stream_ctx.__exit__(None, None, None)
                finally:
                    client.close()

        return _iter_chunks(), media_type, disposition
