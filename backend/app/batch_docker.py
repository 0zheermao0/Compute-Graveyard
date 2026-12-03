"""排队式批量任务 Docker 执行引擎：安全 Runner、容器启动、日志、结果清单与强制清理"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

import docker
from docker.errors import DockerException, NotFound

from app.config import DATA_DIR, PUBLIC_DATASETS
from app.docker_service import ensure_user_dir, get_docker_client
from app.worker_share import master_workspace
from app.workspace_paths import build_file_or_dir_download_response, resolve_safe_path

MAX_LOG_READ_BYTES = 256 * 1024

# Runner 在 PID 1 中直接执行用户脚本子进程（不放进管道子 Shell），确保 SIGTERM/SIGINT 能准确
# 转发到 _CHILD_PID 并在退出前完成 _extract_results 与日志刷盘。
RUNNER_WRAPPER_SCRIPT = r"""#!/bin/bash
set -u

mkdir -p /cg_logs /output

_extract_results() {
  if [ -f /cg_runner/extract_paths.list ]; then
    local idx=0
    while IFS= read -r src || [ -n "$src" ]; do
      [ -z "$src" ] && continue
      idx=$((idx + 1))
      if [ -e "$src" ] && [ ! -L "$src" ]; then
        local base
        base="$(basename "$src")"
        mkdir -p /output/extracted
        local dest="/output/extracted/${idx}_${base}"
        cp -a -- "$src" "$dest" 2>/dev/null || cp -r -- "$src" "$dest" 2>/dev/null || true
      fi
    done < /cg_runner/extract_paths.list
  fi
}

_CHILD_PID=""
_TERM_RECEIVED=0
_on_term() {
  _TERM_RECEIVED=1
  if [ -n "$_CHILD_PID" ]; then
    kill -TERM "$_CHILD_PID" 2>/dev/null || true
  fi
}
trap _on_term TERM INT

# 通过进程替换将 stdout/stderr 同时写入 /cg_logs/run.log 与容器标准输出，且主逻辑留在 PID 1
exec 3>&1 4>&2
exec > >(tee -a /cg_logs/run.log) 2>&1

_run_body() {
  echo "[Compute-Graveyard] Job ${CG_JOB_UID:-unknown} started at $(date -Iseconds)"
  echo "[Compute-Graveyard] Node=${CG_NODE_ID:-local} GPUs=${CG_ASSIGNED_GPUS:-} Output=/output"

  if [ -n "${CG_CONDA_ENV:-}" ]; then
    local conda_sh=""
    for candidate in /opt/conda/etc/profile.d/conda.sh /root/miniconda3/etc/profile.d/conda.sh /workspace/miniconda3/etc/profile.d/conda.sh; do
      if [ -f "$candidate" ]; then
        conda_sh="$candidate"
        break
      fi
    done
    if [ -z "$conda_sh" ] && command -v conda >/dev/null 2>&1; then
      local base_dir
      base_dir="$(conda info --base 2>/dev/null || true)"
      if [ -n "$base_dir" ] && [ -f "$base_dir/etc/profile.d/conda.sh" ]; then
        conda_sh="$base_dir/etc/profile.d/conda.sh"
      fi
    fi
    if [ -z "$conda_sh" ]; then
      echo "[Compute-Graveyard] ERROR: conda 未安装，无法激活环境 ${CG_CONDA_ENV}" >&2
      return 127
    fi
    # shellcheck disable=SC1090
    source "$conda_sh"
    conda activate "$CG_CONDA_ENV" || {
      echo "[Compute-Graveyard] ERROR: 激活 conda 环境 ${CG_CONDA_ENV} 失败" >&2
      return 1
    }
    echo "[Compute-Graveyard] Activated conda env: ${CG_CONDA_ENV}"
  fi

  local workdir="/workspace"
  if [ -n "${CG_WORKDIR:-}" ]; then
    workdir="/workspace/${CG_WORKDIR}"
  fi
  if [ ! -d "$workdir" ]; then
    echo "[Compute-Graveyard] ERROR: 工作目录不存在: $workdir" >&2
    return 2
  fi
  cd "$workdir"

  if [ -f /cg_runner/setup.sh ]; then
    echo "[Compute-Graveyard] Running setup commands..."
    bash -e /cg_runner/setup.sh &
    _CHILD_PID=$!
    wait "$_CHILD_PID"
    local setup_rc=$?
    _CHILD_PID=""
    if [ "$setup_rc" -ne 0 ]; then
      echo "[Compute-Graveyard] ERROR: 环境准备命令失败 (exit=$setup_rc)" >&2
      return "$setup_rc"
    fi
  fi

  echo "[Compute-Graveyard] Running experiment script..."
  if [ "${CG_SCRIPT_MODE:-inline}" = "workspace_path" ]; then
    local script_full="/workspace/${CG_SCRIPT_PATH}"
    if [ ! -f "$script_full" ]; then
      echo "[Compute-Graveyard] ERROR: 脚本文件不存在: $script_full" >&2
      return 2
    fi
    case "$script_full" in
      *.py)
        python3 "$script_full" &
        ;;
      *)
        bash "$script_full" &
        ;;
    esac
  else
    bash /cg_runner/user_script.sh &
  fi
  _CHILD_PID=$!
  wait "$_CHILD_PID"
  local rc=$?
  _CHILD_PID=""
  return "$rc"
}

set +e
_run_body
USER_EXIT=$?
if [ "$_TERM_RECEIVED" -eq 1 ] && [ "$USER_EXIT" -eq 0 ]; then
  USER_EXIT=143
fi

echo "[Compute-Graveyard] Extracting results (exit=${USER_EXIT})..."
_extract_results
printf "%s\n" "$USER_EXIT" > /cg_logs/exit_code
echo "[Compute-Graveyard] Job finished at $(date -Iseconds) with exit code ${USER_EXIT}"

# 关闭进程替换管道并等待 tee 刷盘完成
exec 1>&3 2>&4 3>&- 4>&-
wait 2>/dev/null || true
exit "$USER_EXIT"
"""


def resolve_execution_workspace_root(username: str, *, use_master_namespace: bool = False) -> Path:
    if use_master_namespace:
        return Path(master_workspace(username))
    return Path(ensure_user_dir(username))


def _runtime_runner_dir(job_uid: str) -> Path:
    """将不可变 Runner 脚本放在后端私有的 DATA_DIR/batch_runtime/<job_uid>，与可写 /workspace 隔离。"""
    if not job_uid or "/" in job_uid or "\\" in job_uid or ".." in job_uid:
        raise ValueError("非法的 job_uid")
    base = Path(DATA_DIR) / "batch_runtime"
    base.mkdir(parents=True, exist_ok=True)
    if base.is_symlink():
        raise ValueError("batch_runtime 目录不能是符号链接")
    target = base / job_uid
    if target.is_symlink():
        raise ValueError("任务运行目录不能是符号链接")
    target.mkdir(mode=0o755, exist_ok=True)
    return target


def _cleanup_runtime_runner_dir(job_uid: str) -> None:
    try:
        target = Path(DATA_DIR) / "batch_runtime" / job_uid
        if target.exists() and not target.is_symlink() and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    except OSError:
        pass


def _atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    """使用 O_EXCL|O_NOFOLLOW + 随机临时文件名安全原子写入，杜绝符号链接覆盖与权限提权。"""
    if path.parent.is_symlink():
        raise ValueError(f"父目录不能是符号链接: {path.parent}")
    if path.is_symlink():
        raise ValueError(f"目标文件不能是符号链接: {path.name}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    tmp_path = path.parent / f".{path.name}.tmp.{secrets.token_hex(8)}"
    data = content.encode("utf-8")
    fd = os.open(str(tmp_path), flags, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    if path.is_symlink():
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise ValueError(f"目标文件不能是符号链接: {path.name}")
    os.replace(tmp_path, path)


def _open_regular_nofollow(path: Path) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("目标不是常规文件")
    except BaseException:
        os.close(fd)
        raise
    return fd


def check_workspace_script_exists(workspace_root: Path, script_path: str) -> tuple[bool, str]:
    try:
        full = resolve_safe_path(workspace_root, script_path, allow_root=False)
    except ValueError as exc:
        return False, str(exc)
    if not full.exists():
        return False, f"工作区脚本不存在: {script_path}"
    if not full.is_file():
        return False, f"工作区脚本不是常规文件: {script_path}"
    return True, str(full)


def ensure_batch_image(image: str) -> None:
    """确保镜像已拉取（应在获取全局 GPU 锁之前调用，避免长时间阻塞 API）。"""
    try:
        client = get_docker_client()
        try:
            client.images.get(image)
        except docker.errors.ImageNotFound:
            client.images.pull(image)
    except DockerException as exc:
        raise RuntimeError(f"拉取镜像 {image} 失败: {exc}") from exc


def prepare_job_workspace(workspace_root: Path, spec: dict[str, Any]) -> dict[str, Path]:
    output_dir = str(spec["output_dir"])
    job_uid = str(spec["job_uid"])
    out_root = resolve_safe_path(workspace_root, output_dir, allow_root=False)
    out_root.mkdir(parents=True, exist_ok=True)
    # 再次校验 out_root 及其子目录不为符号链接
    artifacts_dir = resolve_safe_path(out_root, "artifacts", allow_root=False)
    logs_dir = resolve_safe_path(out_root, "logs", allow_root=False)
    for d in (artifacts_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)
        if d.is_symlink():
            raise ValueError(f"输出目录包含非法符号链接: {d.name}")

    runner_dir = _runtime_runner_dir(job_uid)
    _atomic_write_text(runner_dir / "run_wrapper.sh", RUNNER_WRAPPER_SCRIPT, mode=0o755)
    extract_paths = spec.get("extract_paths") or []
    _atomic_write_text(runner_dir / "extract_paths.list", "\n".join(extract_paths) + ("\n" if extract_paths else ""), mode=0o644)

    setup_commands = (spec.get("setup_commands") or "").strip()
    setup_file = runner_dir / "setup.sh"
    if setup_commands:
        _atomic_write_text(setup_file, "#!/bin/bash\nset -euo pipefail\n" + setup_commands + "\n", mode=0o755)
    elif setup_file.exists() and not setup_file.is_symlink():
        setup_file.unlink()

    if spec.get("script_mode") == "inline":
        _atomic_write_text(runner_dir / "user_script.sh", (spec.get("inline_script") or "") + "\n", mode=0o755)

    initial_manifest = {
        "job_id": spec.get("job_id"),
        "job_uid": job_uid,
        "name": spec.get("name"),
        "username": spec.get("username"),
        "node_id": spec.get("node_id"),
        "gpu_ids": spec.get("gpu_ids") or [],
        "image": spec.get("image"),
        "script_mode": spec.get("script_mode"),
        "script_path": spec.get("script_path"),
        "working_dir": spec.get("working_dir") or "",
        "output_dir": output_dir,
        "status": "running",
        "started_at": datetime.now().isoformat(),
    }
    manifest_path = resolve_safe_path(out_root, "job_manifest.json", allow_root=False)
    _atomic_write_text(manifest_path, json.dumps(initial_manifest, ensure_ascii=False, indent=2), mode=0o644)
    return {
        "out_root": out_root,
        "artifacts_dir": artifacts_dir,
        "logs_dir": logs_dir,
        "runner_dir": runner_dir,
    }


def _find_container_by_job(client, job_uid: str, container_id: str | None = None):
    if container_id:
        try:
            return client.containers.get(container_id)
        except NotFound:
            pass
    matches = client.containers.list(all=True, filters={"label": f"compute-graveyard.job_uid={job_uid}"})
    if matches:
        return matches[0]
    return None


def start_batch_container(workspace_root: Path, spec: dict[str, Any], *, pull_if_missing: bool = True) -> dict[str, Any]:
    """在本地 Docker 守护进程中准备目录并启动排队任务容器（支持按 job_uid 幂等）。"""
    job_id = int(spec["job_id"])
    job_uid = str(spec["job_uid"])
    username = str(spec["username"])
    gpu_ids = sorted(int(g) for g in spec["gpu_ids"])
    if not gpu_ids:
        raise ValueError("排队任务必须分配至少 1 块 GPU")
    if spec.get("script_mode") == "workspace_path":
        ok, detail = check_workspace_script_exists(workspace_root, str(spec.get("script_path") or ""))
        if not ok:
            raise ValueError(detail)
    working_dir = str(spec.get("working_dir") or "").strip()
    if working_dir:
        wd = resolve_safe_path(workspace_root, working_dir, allow_root=False)
        if not wd.exists() or not wd.is_dir():
            raise ValueError(f"工作目录不存在: {working_dir}")

    dirs = prepare_job_workspace(workspace_root, spec)
    container_name = str(spec.get("container_name") or f"labbatch-{username}-{job_uid}")
    image = str(spec["image"])
    mem_limit_gb = max(1, int(spec.get("mem_limit_gb") or 32))

    try:
        client = get_docker_client()
        existing = _find_container_by_job(client, job_uid)
        if existing is not None:
            existing.reload()
            return {"container_id": existing.id, "container_name": existing.name, "status": existing.status}
        if pull_if_missing:
            try:
                client.images.get(image)
            except docker.errors.ImageNotFound:
                client.images.pull(image)

        volumes = {
            str(workspace_root): {"bind": "/workspace", "mode": "rw"},
            str(dirs["artifacts_dir"]): {"bind": "/output", "mode": "rw"},
            str(dirs["logs_dir"]): {"bind": "/cg_logs", "mode": "rw"},
            str(dirs["runner_dir"]): {"bind": "/cg_runner", "mode": "ro"},
        }
        if os.path.exists(str(PUBLIC_DATASETS)):
            volumes[str(PUBLIC_DATASETS)] = {"bind": "/datasets", "mode": "ro"}

        env = dict(spec.get("env_vars") or {})
        env.update({
            "TZ": "Asia/Shanghai",
            "CG_JOB_ID": str(job_id),
            "CG_JOB_UID": job_uid,
            "CG_NODE_ID": str(spec.get("node_id") or ""),
            "CG_ASSIGNED_GPUS": ",".join(map(str, gpu_ids)),
            "CG_CONDA_ENV": str(spec.get("conda_env") or ""),
            "CG_WORKDIR": working_dir,
            "CG_SCRIPT_MODE": str(spec.get("script_mode") or "inline"),
            "CG_SCRIPT_PATH": str(spec.get("script_path") or ""),
            "CG_OUTPUT_DIR": "/output",
            "CG_WORKSPACE": "/workspace",
        })

        device_requests = [
            docker.types.DeviceRequest(
                driver="nvidia",
                device_ids=[str(i) for i in gpu_ids],
                capabilities=[["gpu"]],
            )
        ]

        container = client.containers.run(
            image,
            name=container_name,
            entrypoint=["/bin/bash", "/cg_runner/run_wrapper.sh"],
            detach=True,
            device_requests=device_requests,
            volumes=volumes,
            environment=env,
            labels={
                "compute-graveyard.managed": "true",
                "compute-graveyard.kind": "batch_job",
                "compute-graveyard.job_id": str(job_id),
                "compute-graveyard.job_uid": job_uid,
                "compute-graveyard.username": username,
                "compute-graveyard.gpu_ids": ",".join(map(str, gpu_ids)),
            },
            mem_limit=f"{mem_limit_gb}g",
            shm_size=f"{min(32, max(1, mem_limit_gb))}g",
            privileged=False,
            security_opt=["no-new-privileges:true"],
            pids_limit=4096,
            restart_policy={"Name": "no"},
        )
        cid = container.id if hasattr(container, "id") else str(container)
        return {"container_id": cid, "container_name": container_name, "status": "running"}
    except DockerException as exc:
        raise RuntimeError(f"启动排队任务容器失败: {exc}") from exc


def inspect_batch_container(job_uid: str, container_id: str | None = None) -> dict[str, Any]:
    try:
        client = get_docker_client()
        container = _find_container_by_job(client, job_uid, container_id)
        if container is None:
            return {"exists": False, "container_id": container_id, "status": "missing", "running": False, "exit_code": None, "oom_killed": False}
        container.reload()
        state = container.attrs.get("State") or {}
        status = str(container.status or state.get("Status") or "unknown")
        return {
            "exists": True,
            "container_id": container.id,
            "container_name": container.name,
            "status": status,
            "running": status in {"running", "created", "restarting", "paused"},
            "exit_code": state.get("ExitCode") if status in {"exited", "dead"} else None,
            "oom_killed": bool(state.get("OOMKilled", False)),
            "finished_at": state.get("FinishedAt"),
        }
    except DockerException as exc:
        raise RuntimeError(f"查询排队任务容器状态失败: {exc}") from exc


def stop_batch_container(job_uid: str, container_id: str | None = None, timeout: int = 15) -> bool:
    try:
        client = get_docker_client()
        container = _find_container_by_job(client, job_uid, container_id)
        if container is None:
            return True
        container.reload()
        if container.status in {"running", "restarting", "paused"}:
            try:
                container.stop(timeout=timeout)
            except DockerException:
                container.kill()
        return True
    except NotFound:
        return True
    except DockerException:
        return False


def scan_artifacts_summary(artifacts_dir: Path, max_preview: int = 50) -> dict[str, Any]:
    if not artifacts_dir.exists() or not artifacts_dir.is_dir() or artifacts_dir.is_symlink():
        return {"file_count": 0, "total_bytes": 0, "preview_files": []}
    root = artifacts_dir.resolve()
    file_count = 0
    total_bytes = 0
    preview: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = [d for d in sorted(dirnames) if not (cur / d).is_symlink()]
        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                resolved = fpath.resolve()
                resolved.relative_to(root)
                size = resolved.stat().st_size
            except (OSError, ValueError):
                continue
            file_count += 1
            total_bytes += size
            if len(preview) < max_preview:
                preview.append({
                    "path": str(resolved.relative_to(root)).replace("\\", "/"),
                    "size": size,
                })
    return {"file_count": file_count, "total_bytes": total_bytes, "preview_files": preview}


def finalize_batch_container(
    workspace_root: Path,
    job_meta: dict[str, Any],
    *,
    container_id: str | None = None,
    force_stop: bool = False,
) -> dict[str, Any]:
    """先停止并强制清理 Docker 容器（不受工作区符号链接篡改阻塞），再安全回填日志与写清单。"""
    job_uid = str(job_meta["job_uid"])
    output_dir = str(job_meta["output_dir"])

    exit_code: int | None = None
    oom_killed = False
    cleaned = False
    fallback_logs = ""

    # 1. 优先处理 Docker 容器的停止、日志采集与强制清理，确保即使工作区被用户篡改为符号链接也能释放 GPU
    client = get_docker_client()
    container = _find_container_by_job(client, job_uid, container_id)
    if container is not None:
        container.reload()
        if force_stop and container.status in {"running", "restarting", "paused"}:
            try:
                container.stop(timeout=15)
            except DockerException:
                try:
                    container.kill()
                except DockerException:
                    pass
            container.reload()
        state = container.attrs.get("State") or {}
        if container.status in {"exited", "dead"}:
            exit_code = state.get("ExitCode")
        oom_killed = bool(state.get("OOMKilled", False))

        try:
            raw_logs = container.logs(stdout=True, stderr=True, tail=500)
            fallback_logs = raw_logs.decode("utf-8", errors="replace") if isinstance(raw_logs, bytes) else str(raw_logs or "")
        except DockerException:
            fallback_logs = ""

        try:
            container.remove(force=True)
            cleaned = True
        except NotFound:
            cleaned = True
        except DockerException:
            cleaned = False
    else:
        cleaned = True

    if cleaned:
        _cleanup_runtime_runner_dir(job_uid)

    # 2. 安全写入日志回填、读取退出码回退、扫描产物并写清单（若工作区路径被篡改则跳过但不阻塞清理）
    summary: dict[str, Any] = {"file_count": 0, "total_bytes": 0, "preview_files": []}
    try:
        out_root = resolve_safe_path(workspace_root, output_dir, allow_root=False)
        logs_dir = resolve_safe_path(out_root, "logs", allow_root=False)
        logs_dir.mkdir(parents=True, exist_ok=True)
        run_log = resolve_safe_path(out_root, "logs/run.log", allow_root=False)
        if fallback_logs and (not run_log.exists() or run_log.stat().st_size == 0):
            _atomic_write_text(run_log, fallback_logs, mode=0o644)

        if exit_code is None:
            exit_file = resolve_safe_path(out_root, "logs/exit_code", allow_root=False)
            if exit_file.exists():
                try:
                    fd = _open_regular_nofollow(exit_file)
                    with os.fdopen(fd, "rb") as fh:
                        exit_code = int(fh.read(64).decode("utf-8", errors="ignore").strip())
                except (OSError, ValueError):
                    exit_code = None

        artifacts_dir = resolve_safe_path(out_root, "artifacts", allow_root=False)
        summary = scan_artifacts_summary(artifacts_dir)
        manifest = {
            **job_meta,
            "exit_code": exit_code,
            "oom_killed": oom_killed,
            "container_cleaned": cleaned,
            "result_summary": summary,
            "finished_at": datetime.now().isoformat(),
        }
        manifest_path = resolve_safe_path(out_root, "job_manifest.json", allow_root=False)
        _atomic_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2), mode=0o644)
    except (ValueError, OSError):
        pass

    return {
        "cleaned": cleaned,
        "exit_code": exit_code,
        "oom_killed": oom_killed,
        "result_summary": summary,
    }


def read_batch_logs(workspace_root: Path, output_dir: str, tail: int = 300) -> dict[str, Any]:
    out_root = resolve_safe_path(workspace_root, output_dir, allow_root=False)
    log_path = resolve_safe_path(out_root, "logs/run.log", allow_root=False)
    if not log_path.exists():
        return {"content": "", "truncated": False, "size_bytes": 0}
    try:
        fd = _open_regular_nofollow(log_path)
    except (OSError, ValueError):
        return {"content": "", "truncated": False, "size_bytes": 0}
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        size = st.st_size
        truncated = size > MAX_LOG_READ_BYTES
        if truncated:
            fh.seek(size - MAX_LOG_READ_BYTES)
        raw = fh.read()
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if tail > 0 and len(lines) > tail:
        lines = lines[-tail:]
        truncated = True
    return {"content": "\n".join(lines), "truncated": truncated, "size_bytes": size}


def list_batch_artifacts(workspace_root: Path, output_dir: str, subpath: str = "") -> dict[str, Any]:
    out_root = resolve_safe_path(workspace_root, output_dir, allow_root=False)
    artifacts_root = resolve_safe_path(out_root, "artifacts", allow_root=False)
    if not artifacts_root.exists():
        return {"path": subpath or "", "items": []}
    target = resolve_safe_path(artifacts_root, subpath, allow_root=True)
    if not target.exists():
        return {"path": subpath or "", "items": []}
    if not target.is_dir():
        raise ValueError("目标路径不是目录")
    root_resolved = artifacts_root.resolve()
    items = []
    for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if entry.is_symlink():
            continue
        rel = str(entry.resolve().relative_to(root_resolved)).replace("\\", "/")
        items.append({
            "name": entry.name,
            "path": rel,
            "is_dir": entry.is_dir(),
            "size": entry.stat().st_size if entry.is_file() else None,
        })
    return {"path": subpath or "", "items": items}


def build_batch_download_response(workspace_root: Path, output_dir: str, subpath: str = "", *, job_uid: str = "job"):
    out_root = resolve_safe_path(workspace_root, output_dir, allow_root=False)
    artifacts_root = resolve_safe_path(out_root, "artifacts", allow_root=False)
    if not artifacts_root.exists() or not artifacts_root.is_dir():
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="任务尚无产出目录")
    return build_file_or_dir_download_response(
        artifacts_root,
        subpath,
        default_archive_name=f"{job_uid}-artifacts.tar.gz",
        allow_root=True,
    )
