import hashlib
import json
import logging
from dataclasses import asdict, dataclass

from app.config import (
    DEFAULT_BATCH_ALLOWED_IMAGES,
    DEFAULT_BATCH_JOB_REWARD_DAILY_LIMIT,
    DEFAULT_BATCH_JOB_REWARD_GPU_HOURS,
    DEFAULT_BATCH_JOB_REWARD_MIN_RUNTIME_SECONDS,
    DEFAULT_BATCH_MAX_QUEUED_JOBS_PER_USER,
    DEFAULT_BATCH_MAX_RUNNING_JOBS_PER_USER,
    DEFAULT_BATCH_MAX_TIMEOUT_HOURS,
    DEFAULT_BATCH_MEM_GB_PER_GPU,
    DEFAULT_BATCH_TIMEOUT_HOURS,
    DEFAULT_CPU_MEM_GB,
    DEFAULT_DAILY_CHECKIN_MAX_GPU_HOURS,
    DEFAULT_DAILY_CHECKIN_MIN_GPU_HOURS,
    DEFAULT_GPU_MEM_GB_PER_GPU,
    DEFAULT_IDLE_GPU_DURATION_HOURS,
    DEFAULT_IDLE_GPU_MEMORY_THRESHOLD_PERCENT,
    DEFAULT_IDLE_GPU_RECLAIM_ENABLED,
    DEFAULT_IDLE_GPU_UTIL_THRESHOLD_PERCENT,
    DEFAULT_MAX_GPU_SHARING_USERS,
    DEFAULT_MONTHLY_GPU_HOURS,
    MAX_LEASE_DAYS,
    MAX_REPUTATION_SCORE,
)
from app.database_models import SystemSettings


@dataclass(frozen=True)
class SettingsValues:
    cpu_mem_gb: int
    gpu_mem_gb_per_gpu: int
    max_gpu_sharing_users: int
    idle_gpu_reclaim_enabled: bool
    idle_gpu_util_threshold_percent: int
    idle_gpu_memory_threshold_percent: int
    idle_gpu_duration_hours: int
    max_containers: int = 8
    idle_gpu_dual_low_enabled: bool = True
    idle_gpu_memory_unchanged_enabled: bool = True
    idle_gpu_shrink_enabled: bool = True
    reputation_initial_score: int = 0
    reputation_idle_warning_points: int = 1
    reputation_idle_reclaim_points: int = 2
    reputation_idle_shrink_points: int = 2
    reputation_expiry_reward_points: int = 2
    reputation_tier1_threshold: int = 5
    reputation_tier1_max_days: int = 5
    reputation_tier2_threshold: int = 10
    reputation_tier2_max_days: int = 3
    reputation_tier3_threshold: int = 20
    reputation_tier3_max_days: int = 1
    batch_default_timeout_hours: int = DEFAULT_BATCH_TIMEOUT_HOURS
    batch_max_timeout_hours: int = DEFAULT_BATCH_MAX_TIMEOUT_HOURS
    batch_max_queued_jobs_per_user: int = DEFAULT_BATCH_MAX_QUEUED_JOBS_PER_USER
    batch_max_running_jobs_per_user: int = DEFAULT_BATCH_MAX_RUNNING_JOBS_PER_USER
    batch_mem_gb_per_gpu: int = DEFAULT_BATCH_MEM_GB_PER_GPU
    batch_allowed_images: str = DEFAULT_BATCH_ALLOWED_IMAGES
    default_monthly_gpu_hours: int = DEFAULT_MONTHLY_GPU_HOURS
    batch_job_reward_gpu_hours: int = DEFAULT_BATCH_JOB_REWARD_GPU_HOURS
    batch_job_reward_min_runtime_seconds: int = DEFAULT_BATCH_JOB_REWARD_MIN_RUNTIME_SECONDS
    batch_job_reward_daily_limit: int = DEFAULT_BATCH_JOB_REWARD_DAILY_LIMIT
    daily_checkin_min_gpu_hours: int = DEFAULT_DAILY_CHECKIN_MIN_GPU_HOURS
    daily_checkin_max_gpu_hours: int = DEFAULT_DAILY_CHECKIN_MAX_GPU_HOURS


def parse_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    logging.getLogger(__name__).error("无效布尔配置值 %r，自动回收将关闭", value)
    return False


def validate_settings(values: SettingsValues) -> None:
    for key, value in asdict(values).items():
        if key.startswith("reputation_") and (type(value) is not int or not 0 <= value <= MAX_REPUTATION_SCORE):
            raise ValueError(f"{key} 必须为 0~{MAX_REPUTATION_SCORE} 的整数")
    if not values.reputation_tier1_threshold < values.reputation_tier2_threshold < values.reputation_tier3_threshold:
        raise ValueError("信誉阈值必须递增")
    if not 1 <= values.reputation_tier3_max_days <= values.reputation_tier2_max_days <= values.reputation_tier1_max_days <= MAX_LEASE_DAYS:
        raise ValueError(f"租期必须在 1~{MAX_LEASE_DAYS} 天且各档期限不得递增")
    if type(values.max_containers) is not int or not 1 <= values.max_containers <= 2**31 - 1:
        raise ValueError("系统容器上限必须为正整数且不能超过数据库支持范围")
    if values.cpu_mem_gb < 1:
        raise ValueError("CPU 内存配额最小 1 GB")
    if values.gpu_mem_gb_per_gpu < 1:
        raise ValueError("单卡 GPU 内存配额最小 1 GB")
    if values.max_gpu_sharing_users < 1:
        raise ValueError("单卡最多共用人数至少为 1")
    if not 0 <= values.idle_gpu_util_threshold_percent <= 100:
        raise ValueError("GPU 利用率阈值必须在 0 到 100 之间")
    if not 0 <= values.idle_gpu_memory_threshold_percent <= 100:
        raise ValueError("GPU 显存占用阈值必须在 0 到 100 之间")
    if not 1 <= values.idle_gpu_duration_hours <= 8760:
        raise ValueError("GPU 低利用连续时长必须在 1 到 8760 小时之间")
    if type(values.batch_default_timeout_hours) is not int or not 1 <= values.batch_default_timeout_hours <= 720:
        raise ValueError("排队任务默认超时必须在 1 到 720 小时之间")
    if type(values.batch_max_timeout_hours) is not int or not values.batch_default_timeout_hours <= values.batch_max_timeout_hours <= 720:
        raise ValueError("排队任务最大超时必须不小于默认超时且不超过 720 小时")
    if type(values.batch_max_queued_jobs_per_user) is not int or not 1 <= values.batch_max_queued_jobs_per_user <= 1000:
        raise ValueError("每用户排队任务上限必须在 1 到 1000 之间")
    if type(values.batch_max_running_jobs_per_user) is not int or not 1 <= values.batch_max_running_jobs_per_user <= 100:
        raise ValueError("每用户同时运行任务上限必须在 1 到 100 之间")
    if type(values.batch_mem_gb_per_gpu) is not int or not 1 <= values.batch_mem_gb_per_gpu <= 1024:
        raise ValueError("排队任务单卡内存配额必须在 1 到 1024 GB 之间")
    if not isinstance(values.batch_allowed_images, str) or len(values.batch_allowed_images) > 8192 or "\x00" in values.batch_allowed_images:
        raise ValueError("排队任务允许镜像列表格式无效")
    if type(values.default_monthly_gpu_hours) is not int or not 0 <= values.default_monthly_gpu_hours <= 1_000_000:
        raise ValueError("默认月 GPU 时配额必须为 0 到 1000000 之间的整数")
    if type(values.batch_job_reward_gpu_hours) is not int or not 0 <= values.batch_job_reward_gpu_hours <= 10_000:
        raise ValueError("排队任务成功奖励 GPU 时必须为 0 到 10000 之间的整数")
    if type(values.batch_job_reward_min_runtime_seconds) is not int or not 0 <= values.batch_job_reward_min_runtime_seconds <= 86400:
        raise ValueError("排队任务奖励最短运行时间必须为 0 到 86400 秒之间的整数")
    if type(values.batch_job_reward_daily_limit) is not int or not 0 <= values.batch_job_reward_daily_limit <= 1000:
        raise ValueError("每用户每日排队任务奖励上限必须为 0 到 1000 之间的整数")
    if type(values.daily_checkin_min_gpu_hours) is not int or not 0 <= values.daily_checkin_min_gpu_hours <= 1000:
        raise ValueError("每日签到随机下限必须为 0 到 1000 之间的整数")
    if type(values.daily_checkin_max_gpu_hours) is not int or not values.daily_checkin_min_gpu_hours <= values.daily_checkin_max_gpu_hours <= 1000:
        raise ValueError("每日签到随机上限必须不小于下限且不超过 1000")


def parse_allowed_images(raw: str) -> list[str]:
    entries = []
    for chunk in str(raw or "").replace(",", "\n").splitlines():
        item = chunk.strip()
        if item:
            entries.append(item)
    return entries


def load_settings(db) -> SettingsValues:
    rows = {row.key: row.value for row in db.query(SystemSettings).all()}
    values = SettingsValues(
        max_containers=int(rows.get("max_containers", 8)),
        cpu_mem_gb=int(rows.get("cpu_mem_gb", DEFAULT_CPU_MEM_GB)),
        gpu_mem_gb_per_gpu=int(rows.get("gpu_mem_gb_per_gpu", DEFAULT_GPU_MEM_GB_PER_GPU)),
        max_gpu_sharing_users=int(rows.get("max_gpu_sharing_users", DEFAULT_MAX_GPU_SHARING_USERS)),
        idle_gpu_reclaim_enabled=parse_bool(
            rows.get("idle_gpu_reclaim_enabled") if "idle_gpu_reclaim_enabled" in rows else None,
            parse_bool(DEFAULT_IDLE_GPU_RECLAIM_ENABLED, False),
        ),
        idle_gpu_util_threshold_percent=int(rows.get("idle_gpu_util_threshold_percent", DEFAULT_IDLE_GPU_UTIL_THRESHOLD_PERCENT)),
        idle_gpu_memory_threshold_percent=int(rows.get("idle_gpu_memory_threshold_percent", DEFAULT_IDLE_GPU_MEMORY_THRESHOLD_PERCENT)),
        idle_gpu_duration_hours=int(rows.get("idle_gpu_duration_hours", DEFAULT_IDLE_GPU_DURATION_HOURS)),
        idle_gpu_dual_low_enabled=parse_bool(rows.get("idle_gpu_dual_low_enabled"), True),
        idle_gpu_memory_unchanged_enabled=parse_bool(rows.get("idle_gpu_memory_unchanged_enabled"), True),
        idle_gpu_shrink_enabled=parse_bool(rows.get("idle_gpu_shrink_enabled"), True),
        batch_default_timeout_hours=int(rows.get("batch_default_timeout_hours", DEFAULT_BATCH_TIMEOUT_HOURS)),
        batch_max_timeout_hours=int(rows.get("batch_max_timeout_hours", DEFAULT_BATCH_MAX_TIMEOUT_HOURS)),
        batch_max_queued_jobs_per_user=int(rows.get("batch_max_queued_jobs_per_user", DEFAULT_BATCH_MAX_QUEUED_JOBS_PER_USER)),
        batch_max_running_jobs_per_user=int(rows.get("batch_max_running_jobs_per_user", DEFAULT_BATCH_MAX_RUNNING_JOBS_PER_USER)),
        batch_mem_gb_per_gpu=int(rows.get("batch_mem_gb_per_gpu", DEFAULT_BATCH_MEM_GB_PER_GPU)),
        batch_allowed_images=str(rows.get("batch_allowed_images", DEFAULT_BATCH_ALLOWED_IMAGES)),
        default_monthly_gpu_hours=int(rows.get("default_monthly_gpu_hours", DEFAULT_MONTHLY_GPU_HOURS)),
        batch_job_reward_gpu_hours=int(rows.get("batch_job_reward_gpu_hours", DEFAULT_BATCH_JOB_REWARD_GPU_HOURS)),
        batch_job_reward_min_runtime_seconds=int(rows.get("batch_job_reward_min_runtime_seconds", DEFAULT_BATCH_JOB_REWARD_MIN_RUNTIME_SECONDS)),
        batch_job_reward_daily_limit=int(rows.get("batch_job_reward_daily_limit", DEFAULT_BATCH_JOB_REWARD_DAILY_LIMIT)),
        daily_checkin_min_gpu_hours=int(rows.get("daily_checkin_min_gpu_hours", DEFAULT_DAILY_CHECKIN_MIN_GPU_HOURS)),
        daily_checkin_max_gpu_hours=int(rows.get("daily_checkin_max_gpu_hours", DEFAULT_DAILY_CHECKIN_MAX_GPU_HOURS)),
        **{key: int(rows.get(key, field.default)) for key, field in SettingsValues.__dataclass_fields__.items()
           if key.startswith("reputation_")},
    )
    validate_settings(values)
    return values


def save_settings(db, values: SettingsValues) -> SettingsValues:
    validate_settings(values)
    serialized = asdict(values)
    for key, value in serialized.items():
        stored = "true" if value is True else "false" if value is False else str(value)
        row = db.query(SystemSettings).filter(SystemSettings.key == key).first()
        if row:
            row.value = stored
        else:
            db.add(SystemSettings(key=key, value=stored))
    db.commit()
    return values


def idle_policy_signature(values: SettingsValues) -> str:
    payload = {
        "algorithm": "window-v2",
        "enabled": values.idle_gpu_reclaim_enabled,
        "util": values.idle_gpu_util_threshold_percent,
        "memory": values.idle_gpu_memory_threshold_percent,
        "hours": values.idle_gpu_duration_hours,
        "dual_low_enabled": values.idle_gpu_dual_low_enabled,
        "memory_unchanged_enabled": values.idle_gpu_memory_unchanged_enabled,
        "shrink_enabled": values.idle_gpu_shrink_enabled,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
