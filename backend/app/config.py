"""应用配置"""
import os
import math
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
USER_DATA_BASE = Path(os.getenv("USER_DATA_BASE", "/data/users"))
PUBLIC_DATASETS = Path(os.getenv("PUBLIC_DATASETS", "/data/public_datasets"))
SSH_PORT_START = int(os.getenv("SSH_PORT_START", "20000"))
SSH_PORT_END = int(os.getenv("SSH_PORT_END", "21000"))
# 常用服务端口（容器内固定）：Jupyter=8888, TensorBoard=6006, Web=8080
CONTAINER_SERVICE_PORTS = [8888, 6006, 8080]
SERVICE_PORT_START = int(os.getenv("SERVICE_PORT_START", "30000"))
SERVICE_PORT_END = int(os.getenv("SERVICE_PORT_END", "40000"))
DOCKER_BASE_IMAGE = os.getenv("DOCKER_BASE_IMAGE", "nvidia/cuda:12.0-runtime-ubuntu22.04")
DEFAULT_LEASE_DAYS = int(os.getenv("DEFAULT_LEASE_DAYS", "3"))
MAX_LEASE_DAYS = int(os.getenv("MAX_LEASE_DAYS", "7"))
MAX_REPUTATION_SCORE = 2**31 - 1
MAX_GPUS_PER_USER = int(os.getenv("MAX_GPUS_PER_USER", "2"))
MAX_CONTAINERS_PER_USER = int(os.getenv("MAX_CONTAINERS_PER_USER", "4"))
# 内存配额默认值（单位 GB），可在管理后台动态覆盖
DEFAULT_CPU_MEM_GB = int(os.getenv("DEFAULT_CPU_MEM_GB", "8"))
DEFAULT_GPU_MEM_GB_PER_GPU = int(os.getenv("DEFAULT_GPU_MEM_GB_PER_GPU", "32"))
MAX_CONTAINER_MEMORY_GB = 1024
# 单卡最多允许多少名不同用户共用（管理员可在后台修改）
DEFAULT_MAX_GPU_SHARING_USERS = int(os.getenv("DEFAULT_MAX_GPU_SHARING_USERS", "4"))
DEFAULT_IDLE_GPU_RECLAIM_ENABLED = os.getenv("IDLE_GPU_RECLAIM_ENABLED", "true")
DEFAULT_IDLE_GPU_UTIL_THRESHOLD_PERCENT = int(os.getenv("IDLE_GPU_UTIL_THRESHOLD_PERCENT", "5"))
DEFAULT_IDLE_GPU_MEMORY_THRESHOLD_PERCENT = int(os.getenv("IDLE_GPU_MEMORY_THRESHOLD_PERCENT", "5"))
DEFAULT_IDLE_GPU_DURATION_HOURS = int(os.getenv("IDLE_GPU_DURATION_HOURS", "24"))
DEFAULT_DISK_QUOTA_GB = float(os.getenv("DEFAULT_DISK_QUOTA_GB", "100"))
if DEFAULT_DISK_QUOTA_GB <= 0:
    raise ValueError("DEFAULT_DISK_QUOTA_GB must be positive")
DEFAULT_DISK_QUOTA_BYTES = max(1, int(DEFAULT_DISK_QUOTA_GB * 1024**3))
DISK_QUOTA_SCAN_INTERVAL_MINUTES = int(os.getenv("DISK_QUOTA_SCAN_INTERVAL_MINUTES", "5"))
DISK_QUOTA_GRACE_HOURS = int(os.getenv("DISK_QUOTA_GRACE_HOURS", "24"))
if DISK_QUOTA_SCAN_INTERVAL_MINUTES <= 0:
    raise ValueError("DISK_QUOTA_SCAN_INTERVAL_MINUTES must be positive")
if DISK_QUOTA_GRACE_HOURS <= 0:
    raise ValueError("DISK_QUOTA_GRACE_HOURS must be positive")
JWT_SECRET = os.getenv("JWT_SECRET", "change-this-in-production")
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DATA_DIR / 'lab_gpu.db'}")
CORS_ORIGINS = [value.strip() for value in os.getenv("CORS_ORIGINS", "").split(",") if value.strip()]
# Passkey 配置只能来自受信任的环境变量，不根据请求 Host/Origin 推断。
WEBAUTHN_RP_ID = os.getenv("WEBAUTHN_RP_ID", "").strip().lower() or "localhost"
WEBAUTHN_RP_NAME = os.getenv("WEBAUTHN_RP_NAME", "").strip() or "Compute Graveyard"
WEBAUTHN_ORIGINS = [
    value.strip() for value in os.getenv("WEBAUTHN_ORIGINS", "").split(",") if value.strip()
] or [f"http://localhost:{port}" for port in (5173, 3000, 8000, 8099)]
NOTIFY_WEBHOOK = os.getenv("NOTIFY_WEBHOOK", "")  # 钉钉/飞书 Webhook
INITIAL_ADMIN_USERNAME = os.getenv("INITIAL_ADMIN_USERNAME", "admin").strip().lower()
INITIAL_ADMIN_PASSWORD = os.getenv("INITIAL_ADMIN_PASSWORD", "")
INIT_ADMIN_TOKEN = os.getenv("INIT_ADMIN_TOKEN", "").strip()
NODE_ROLE = os.getenv("NODE_ROLE", "standalone").strip().lower()
if NODE_ROLE not in {"standalone", "master", "worker"}:
    raise ValueError("NODE_ROLE must be standalone, master, or worker")
NODE_ID = os.getenv("NODE_ID", "local").strip() or "local"
NODE_NAME = os.getenv("NODE_NAME", NODE_ID).strip() or NODE_ID
NODE_PUBLIC_HOST = os.getenv("NODE_PUBLIC_HOST", "localhost").strip() or "localhost"
NODE_SERVICE_SCHEME = os.getenv("NODE_SERVICE_SCHEME", "http").strip().lower()
if NODE_SERVICE_SCHEME not in {"http", "https"}:
    raise ValueError("NODE_SERVICE_SCHEME must be http or https")
AGENT_API_TOKEN = os.getenv("AGENT_API_TOKEN", "").strip()
MASTER_API_URL = os.getenv("MASTER_API_URL", "").strip()
AGENT_REQUEST_TIMEOUT_SECONDS = float(os.getenv("AGENT_REQUEST_TIMEOUT_SECONDS", "10"))
if AGENT_REQUEST_TIMEOUT_SECONDS <= 0:
    raise ValueError("AGENT_REQUEST_TIMEOUT_SECONDS must be positive")
AGENT_MERGE_TIMEOUT_SECONDS = float(os.getenv("AGENT_MERGE_TIMEOUT_SECONDS", "900"))
if not math.isfinite(AGENT_MERGE_TIMEOUT_SECONDS) or not AGENT_REQUEST_TIMEOUT_SECONDS < AGENT_MERGE_TIMEOUT_SECONDS <= 3600:
    raise ValueError("AGENT_MERGE_TIMEOUT_SECONDS must exceed agent request timeout and be at most 3600")
AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS = float(os.getenv("AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS", "300"))
if not math.isfinite(AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS) or not AGENT_REQUEST_TIMEOUT_SECONDS < AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS <= 3600:
    raise ValueError("AGENT_BATCH_LAUNCH_TIMEOUT_SECONDS must exceed agent request timeout and be at most 3600")
# 排队式批量任务默认配置（可在管理后台动态覆盖）
DEFAULT_BATCH_TIMEOUT_HOURS = int(os.getenv("DEFAULT_BATCH_TIMEOUT_HOURS", "24"))
DEFAULT_BATCH_MAX_TIMEOUT_HOURS = int(os.getenv("DEFAULT_BATCH_MAX_TIMEOUT_HOURS", "72"))
DEFAULT_BATCH_MAX_QUEUED_JOBS_PER_USER = int(os.getenv("DEFAULT_BATCH_MAX_QUEUED_JOBS_PER_USER", "5"))
DEFAULT_BATCH_MAX_RUNNING_JOBS_PER_USER = int(os.getenv("DEFAULT_BATCH_MAX_RUNNING_JOBS_PER_USER", "2"))
DEFAULT_BATCH_MEM_GB_PER_GPU = int(os.getenv("DEFAULT_BATCH_MEM_GB_PER_GPU", str(DEFAULT_GPU_MEM_GB_PER_GPU)))
DEFAULT_BATCH_ALLOWED_IMAGES = os.getenv("DEFAULT_BATCH_ALLOWED_IMAGES", "").strip()
BATCH_DOWNLOAD_MAX_BYTES = int(os.getenv("BATCH_DOWNLOAD_MAX_BYTES", str(2 * 1024**3)))
# 用户组与月度 GPU 时配额默认配置（可在管理后台动态覆盖）
DEFAULT_MONTHLY_GPU_HOURS = int(os.getenv("DEFAULT_MONTHLY_GPU_HOURS", "700"))
DEFAULT_BATCH_JOB_REWARD_GPU_HOURS = int(os.getenv("DEFAULT_BATCH_JOB_REWARD_GPU_HOURS", "3"))
DEFAULT_BATCH_JOB_REWARD_MIN_RUNTIME_SECONDS = int(os.getenv("DEFAULT_BATCH_JOB_REWARD_MIN_RUNTIME_SECONDS", "60"))
DEFAULT_BATCH_JOB_REWARD_DAILY_LIMIT = int(os.getenv("DEFAULT_BATCH_JOB_REWARD_DAILY_LIMIT", "5"))
DEFAULT_DAILY_CHECKIN_MIN_GPU_HOURS = int(os.getenv("DEFAULT_DAILY_CHECKIN_MIN_GPU_HOURS", "1"))
DEFAULT_DAILY_CHECKIN_MAX_GPU_HOURS = int(os.getenv("DEFAULT_DAILY_CHECKIN_MAX_GPU_HOURS", "6"))

