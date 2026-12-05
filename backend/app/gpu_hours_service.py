"""用户组月度 GPU 时配额、SSH 容器实时消耗计费、每日签到与排队任务奖励服务"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import random
from typing import Any, Iterable
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, or_, update
from sqlalchemy.exc import IntegrityError

from app.database_models import (
    BatchJobModel,
    ContainerModel,
    GpuHourRewardModel,
    GpuHourUsageSegmentModel,
    UserGroupModel,
    UserModel,
)
from app.settings_service import load_settings

_SYS_RANDOM = random.SystemRandom()


def current_month_key(now: datetime | None = None) -> str:
    ts = now or datetime.now()
    return ts.strftime("%Y-%m")


def current_date_key(now: datetime | None = None) -> str:
    ts = now or datetime.now()
    return ts.strftime("%Y-%m-%d")


def month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """返回自然月 [month_start, next_month_start) 边界（本地时间）。"""
    ts = now or datetime.now()
    start = datetime(ts.year, ts.month, 1, 0, 0, 0)
    if ts.month == 12:
        end = datetime(ts.year + 1, 1, 1, 0, 0, 0)
    else:
        end = datetime(ts.year, ts.month + 1, 1, 0, 0, 0)
    return start, end


def parse_gpu_count(gpu_ids: str | Iterable[int] | None) -> int:
    if gpu_ids is None:
        return 0
    if isinstance(gpu_ids, str):
        return len([part for part in gpu_ids.split(",") if part.strip()])
    return len(list(gpu_ids))


def _segment_overlap_hours(
    started_at: datetime,
    ended_at: datetime | None,
    window_start: datetime,
    effective_end: datetime,
    gpu_count: int,
) -> float:
    if gpu_count <= 0:
        return 0.0
    seg_end = ended_at if ended_at is not None else effective_end
    if seg_end > effective_end:
        seg_end = effective_end
    seg_start = started_at if started_at > window_start else window_start
    if seg_end <= seg_start:
        return 0.0
    return ((seg_end - seg_start).total_seconds() / 3600.0) * gpu_count


def open_container_gpu_segment(
    db,
    container: ContainerModel,
    *,
    now: datetime | None = None,
) -> GpuHourUsageSegmentModel | None:
    """为进入 running 状态的 SSH GPU 容器开启计费区间（纯 CPU 容器不开启）。调用方负责提交事务。"""
    if not hasattr(db, "query") or not hasattr(db, "add"):
        return None
    gpu_count = parse_gpu_count(getattr(container, "gpu_ids", ""))
    if gpu_count <= 0:
        return None
    ts = now or datetime.now()
    if container.id is None and hasattr(db, "flush"):
        db.flush()
    existing_open = [
        seg
        for seg in db.query(GpuHourUsageSegmentModel)
        .filter(
            GpuHourUsageSegmentModel.container_id == container.id,
            GpuHourUsageSegmentModel.ended_at.is_(None),
        )
        .all()
        if isinstance(seg, GpuHourUsageSegmentModel)
    ]
    if len(existing_open) == 1 and existing_open[0].gpu_count == gpu_count:
        return existing_open[0]
    for seg in existing_open:
        seg.ended_at = max(seg.started_at, ts)
    segment = GpuHourUsageSegmentModel(
        user_id=container.user_id,
        container_id=container.id,
        container_name=container.name or "",
        gpu_count=gpu_count,
        started_at=ts,
        ended_at=None,
    )
    db.add(segment)
    return segment


def close_container_gpu_segment(
    db,
    container_id: int | None,
    *,
    ended_at: datetime | None = None,
) -> int:
    """关闭指定容器的未结束计费区间。调用方负责提交事务。"""
    if container_id is None or not hasattr(db, "query"):
        return 0
    ts = ended_at or datetime.now()
    open_segments = [
        seg
        for seg in db.query(GpuHourUsageSegmentModel)
        .filter(
            GpuHourUsageSegmentModel.container_id == container_id,
            GpuHourUsageSegmentModel.ended_at.is_(None),
        )
        .all()
        if isinstance(seg, GpuHourUsageSegmentModel)
    ]
    for seg in open_segments:
        seg.ended_at = max(seg.started_at, ts)
    return len(open_segments)


def resize_container_gpu_segment(
    db,
    container: ContainerModel,
    new_gpu_count: int,
    *,
    now: datetime | None = None,
) -> GpuHourUsageSegmentModel | None:
    """容器合并新 GPU 或自动缩卡后无缝切换计费区间（幂等）。调用方负责提交事务。"""
    if not hasattr(db, "query") or not hasattr(db, "add"):
        return None
    ts = now or datetime.now()
    open_segments = [
        seg
        for seg in db.query(GpuHourUsageSegmentModel)
        .filter(
            GpuHourUsageSegmentModel.container_id == container.id,
            GpuHourUsageSegmentModel.ended_at.is_(None),
        )
        .all()
        if isinstance(seg, GpuHourUsageSegmentModel)
    ]
    if new_gpu_count <= 0:
        for seg in open_segments:
            seg.ended_at = max(seg.started_at, ts)
        return None
    if len(open_segments) == 1 and open_segments[0].gpu_count == new_gpu_count:
        return open_segments[0]
    for seg in open_segments:
        seg.ended_at = max(seg.started_at, ts)
    segment = GpuHourUsageSegmentModel(
        user_id=container.user_id,
        container_id=container.id,
        container_name=container.name or "",
        gpu_count=new_gpu_count,
        started_at=ts,
        ended_at=None,
    )
    db.add(segment)
    return segment


def sync_running_container_segments(
    db,
    user_id: int | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """自愈校准运行中 SSH GPU 容器与开放计费区间的一致性。调用方负责提交事务。"""
    ts = now or datetime.now()
    open_query = db.query(GpuHourUsageSegmentModel).filter(GpuHourUsageSegmentModel.ended_at.is_(None))
    if user_id is not None:
        open_query = open_query.filter(GpuHourUsageSegmentModel.user_id == user_id)
    open_segments = open_query.all()

    container_query = db.query(ContainerModel)
    if user_id is not None:
        container_query = container_query.filter(ContainerModel.user_id == user_id)
    containers_by_id = {c.id: c for c in container_query.all()}

    closed_count = 0
    open_by_cid: dict[int, list[GpuHourUsageSegmentModel]] = defaultdict(list)
    for seg in open_segments:
        c = containers_by_id.get(seg.container_id) if seg.container_id is not None else None
        if c is None or c.status not in ("running", "merging") or parse_gpu_count(c.gpu_ids) <= 0:
            fallback_end = (c.stopped_at or c.removed_at or ts) if c is not None else ts
            seg.ended_at = max(seg.started_at, fallback_end)
            closed_count += 1
        else:
            open_by_cid[c.id].append(seg)

    opened_count = 0
    for c in containers_by_id.values():
        if c.status != "running":
            continue
        gpu_count = parse_gpu_count(c.gpu_ids)
        if gpu_count <= 0:
            continue
        segs = open_by_cid.get(c.id, [])
        if not segs:
            db.add(
                GpuHourUsageSegmentModel(
                    user_id=c.user_id,
                    container_id=c.id,
                    container_name=c.name or "",
                    gpu_count=gpu_count,
                    started_at=ts,
                    ended_at=None,
                )
            )
            opened_count += 1
        elif len(segs) > 1 or segs[0].gpu_count != gpu_count:
            for seg in segs:
                seg.ended_at = max(seg.started_at, ts)
                closed_count += 1
            db.add(
                GpuHourUsageSegmentModel(
                    user_id=c.user_id,
                    container_id=c.id,
                    container_name=c.name or "",
                    gpu_count=gpu_count,
                    started_at=ts,
                    ended_at=None,
                )
            )
            opened_count += 1

    return {"closed": closed_count, "opened": opened_count}


def _resolve_base_quota(
    user: UserModel,
    group: UserGroupModel | None,
    default_hours: int,
) -> tuple[int | None, str | None, float, int | None, str]:
    override = getattr(user, "monthly_gpu_hours_override", None)
    group_id = group.id if group is not None else None
    group_name = group.name if group is not None else None
    if override is not None:
        return group_id, group_name, float(override), int(override), "custom"
    if group is not None:
        return group_id, group_name, float(group.monthly_gpu_hours), None, "group"
    return None, None, float(default_hours), None, "default"


def get_user_gpu_hours_summary(
    db,
    user: UserModel,
    *,
    now: datetime | None = None,
    include_ledger: bool = False,
) -> dict[str, Any]:
    ts = now or datetime.now()
    m_key = current_month_key(ts)
    d_key = current_date_key(ts)
    m_start, m_end = month_bounds(ts)
    effective_end = min(ts, m_end)

    settings = load_settings(db)
    group = db.get(UserGroupModel, user.group_id) if getattr(user, "group_id", None) is not None else None
    group_id, group_name, base_quota_hours, override_hours, quota_source = _resolve_base_quota(
        user, group, settings.default_monthly_gpu_hours
    )
    exempt = user.role == "admin"

    segments = (
        db.query(GpuHourUsageSegmentModel)
        .filter(
            GpuHourUsageSegmentModel.user_id == user.id,
            GpuHourUsageSegmentModel.started_at < effective_end,
            or_(
                GpuHourUsageSegmentModel.ended_at.is_(None),
                GpuHourUsageSegmentModel.ended_at > m_start,
            ),
        )
        .order_by(GpuHourUsageSegmentModel.started_at.desc(), GpuHourUsageSegmentModel.id.desc())
        .all()
    )

    used_exact = 0.0
    active_gpu_count = 0
    for seg in segments:
        used_exact += _segment_overlap_hours(seg.started_at, seg.ended_at, m_start, effective_end, seg.gpu_count)
        if seg.ended_at is None:
            active_gpu_count += seg.gpu_count

    month_rewards = (
        db.query(GpuHourRewardModel)
        .filter(
            GpuHourRewardModel.user_id == user.id,
            GpuHourRewardModel.month_key == m_key,
        )
        .order_by(GpuHourRewardModel.created_at.desc(), GpuHourRewardModel.id.desc())
        .all()
    )

    checkin_bonus_hours = 0.0
    batch_reward_hours = 0.0
    admin_adjust_hours = 0.0
    today_checkin_hours: int | None = None
    for row in month_rewards:
        if row.source == "daily_checkin":
            checkin_bonus_hours += float(row.amount_hours)
            if row.reward_date == d_key:
                today_checkin_hours = int(row.amount_hours)
        elif row.source == "batch_job_reward":
            batch_reward_hours += float(row.amount_hours)
        elif row.source == "admin_adjust":
            admin_adjust_hours += float(row.amount_hours)
        else:
            batch_reward_hours += float(row.amount_hours)

    bonus_hours = checkin_bonus_hours + batch_reward_hours + admin_adjust_hours
    total_quota_hours = max(0.0, base_quota_hours + bonus_hours)
    raw_remaining = total_quota_hours - used_exact
    exhausted = (not exempt) and (raw_remaining <= 1e-9)
    remaining_hours = max(0.0, raw_remaining)
    overdraft_hours = max(0.0, -raw_remaining)

    payload: dict[str, Any] = {
        "month_key": m_key,
        "exempt": exempt,
        "group_id": group_id,
        "group_name": group_name,
        "monthly_gpu_hours_override": override_hours,
        "quota_source": quota_source,
        "base_quota_hours": round(base_quota_hours, 2),
        "bonus_hours": round(bonus_hours, 2),
        "checkin_bonus_hours": round(checkin_bonus_hours, 2),
        "batch_reward_hours": round(batch_reward_hours, 2),
        "admin_adjust_hours": round(admin_adjust_hours, 2),
        "total_quota_hours": round(total_quota_hours, 2),
        "used_hours": round(used_exact, 2),
        "remaining_hours": round(remaining_hours, 2),
        "overdraft_hours": round(overdraft_hours, 2),
        "exhausted": exhausted,
        "active_gpu_count": active_gpu_count,
        "checked_in_today": today_checkin_hours is not None,
        "today_checkin_hours": today_checkin_hours,
        "checkin_min_hours": settings.daily_checkin_min_gpu_hours,
        "checkin_max_hours": settings.daily_checkin_max_gpu_hours,
        "batch_reward_hours_per_job": settings.batch_job_reward_gpu_hours,
        "next_reset_at": m_end.isoformat(),
    }

    if include_ledger:
        payload["recent_rewards"] = [
            {
                "id": row.id,
                "source": row.source,
                "amount_hours": int(row.amount_hours),
                "reason": row.reason or "",
                "reward_date": row.reward_date,
                "batch_job_id": row.batch_job_id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in month_rewards[:30]
        ]
        payload["recent_usage_segments"] = [
            {
                "id": seg.id,
                "container_id": seg.container_id,
                "container_name": seg.container_name or "",
                "gpu_count": seg.gpu_count,
                "started_at": seg.started_at.isoformat() if seg.started_at else None,
                "ended_at": seg.ended_at.isoformat() if seg.ended_at else None,
                "running": seg.ended_at is None,
                "month_gpu_hours": round(
                    _segment_overlap_hours(seg.started_at, seg.ended_at, m_start, effective_end, seg.gpu_count),
                    2,
                ),
            }
            for seg in segments[:30]
        ]

    return payload


def batch_user_gpu_hours_summaries(
    db,
    users: list[UserModel],
    *,
    now: datetime | None = None,
) -> dict[int, dict[str, Any]]:
    """批量计算用户月度 GPU 时摘要，供管理员用户列表展示，避免 N+1 查询。"""
    if not users:
        return {}
    ts = now or datetime.now()
    m_key = current_month_key(ts)
    m_start, m_end = month_bounds(ts)
    effective_end = min(ts, m_end)
    settings = load_settings(db)

    groups_by_id = {g.id: g for g in db.query(UserGroupModel).all()}
    user_ids = [u.id for u in users]

    used_by_user: dict[int, float] = defaultdict(float)
    active_gpus_by_user: dict[int, int] = defaultdict(int)
    segments = (
        db.query(GpuHourUsageSegmentModel)
        .filter(
            GpuHourUsageSegmentModel.user_id.in_(user_ids),
            GpuHourUsageSegmentModel.started_at < effective_end,
            or_(
                GpuHourUsageSegmentModel.ended_at.is_(None),
                GpuHourUsageSegmentModel.ended_at > m_start,
            ),
        )
        .all()
    )
    for seg in segments:
        used_by_user[seg.user_id] += _segment_overlap_hours(
            seg.started_at, seg.ended_at, m_start, effective_end, seg.gpu_count
        )
        if seg.ended_at is None:
            active_gpus_by_user[seg.user_id] += seg.gpu_count

    bonus_by_user: dict[int, float] = defaultdict(float)
    reward_rows = (
        db.query(GpuHourRewardModel.user_id, func.coalesce(func.sum(GpuHourRewardModel.amount_hours), 0))
        .filter(
            GpuHourRewardModel.user_id.in_(user_ids),
            GpuHourRewardModel.month_key == m_key,
        )
        .group_by(GpuHourRewardModel.user_id)
        .all()
    )
    for uid, total_bonus in reward_rows:
        bonus_by_user[uid] = float(total_bonus or 0)

    summaries: dict[int, dict[str, Any]] = {}
    for u in users:
        group = groups_by_id.get(getattr(u, "group_id", None))
        gid, gname, base_quota, override_hours, quota_source = _resolve_base_quota(
            u, group, settings.default_monthly_gpu_hours
        )
        bonus = bonus_by_user.get(u.id, 0.0)
        used = used_by_user.get(u.id, 0.0)
        total = max(0.0, base_quota + bonus)
        raw_remaining = total - used
        exempt = u.role == "admin"
        summaries[u.id] = {
            "group_id": gid,
            "group_name": gname,
            "monthly_gpu_hours_override": override_hours,
            "gpu_hours_quota_source": quota_source,
            "gpu_hours_monthly_quota": round(base_quota, 2),
            "gpu_hours_bonus": round(bonus, 2),
            "gpu_hours_total": round(total, 2),
            "gpu_hours_used": round(used, 2),
            "gpu_hours_remaining": round(max(0.0, raw_remaining), 2),
            "gpu_hours_exhausted": (not exempt) and (raw_remaining <= 1e-9),
            "gpu_hours_exempt": exempt,
            "gpu_hours_active_gpus": active_gpus_by_user.get(u.id, 0),
        }
    return summaries


def is_gpu_hours_exhausted(db, user: UserModel, *, now: datetime | None = None) -> bool:
    if user.role == "admin":
        return False
    return bool(get_user_gpu_hours_summary(db, user, now=now)["exhausted"])


def enforce_gpu_hours_available(
    db,
    user: UserModel,
    action: str = "申请 GPU 容器",
    *,
    now: datetime | None = None,
) -> None:
    if user.role == "admin":
        return
    summary = get_user_gpu_hours_summary(db, user, now=now)
    if summary["exhausted"]:
        raise HTTPException(
            status_code=400,
            detail=(
                f"本月 GPU 时配额已耗尽（已用 {summary['used_hours']:.2f} / 总计 {summary['total_quota_hours']:.2f} GPU时），"
                f"无法{action}。可通过每日签到或完成排队式 GPU 任务获取配额，或等待下月 1 日刷新。"
            ),
        )


def _lock_user_row(db, user_id: int) -> None:
    db.flush()
    db.execute(
        update(UserModel)
        .where(UserModel.id == user_id)
        .values(username=UserModel.username)
        .execution_options(synchronize_session=False)
    )


def perform_daily_checkin(
    db,
    user: UserModel,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """执行每日签到随机获取 GPU 时配额（同日并发安全且幂等）。"""
    if not user.approved and user.role != "admin":
        raise HTTPException(status_code=403, detail="账号尚未通过管理员审批")
    ts = now or datetime.now()
    m_key = current_month_key(ts)
    d_key = current_date_key(ts)
    event_key = f"checkin-{user.id}-{d_key}"

    _lock_user_row(db, user.id)
    existing = db.query(GpuHourRewardModel).filter(GpuHourRewardModel.event_key == event_key).first()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"今日已完成签到（已领取 +{existing.amount_hours} GPU时），请明天再来",
        )

    settings = load_settings(db)
    low = settings.daily_checkin_min_gpu_hours
    high = settings.daily_checkin_max_gpu_hours
    awarded = _SYS_RANDOM.randint(low, high)

    row = GpuHourRewardModel(
        user_id=user.id,
        month_key=m_key,
        reward_date=d_key,
        event_key=event_key,
        source="daily_checkin",
        amount_hours=awarded,
        reason=f"每日签到随机奖励（范围 {low}~{high} GPU时）",
        created_at=ts,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        existing = db.query(GpuHourRewardModel).filter(GpuHourRewardModel.event_key == event_key).first()
        amount = existing.amount_hours if existing else 0
        raise HTTPException(
            status_code=409,
            detail=f"今日已完成签到（已领取 +{amount} GPU时），请明天再来",
        )
    db.commit()
    summary = get_user_gpu_hours_summary(db, user, now=ts)
    return {
        "awarded_hours": awarded,
        "date": d_key,
        "month_key": m_key,
        "summary": summary,
    }


def maybe_award_batch_job_gpu_hours(
    db,
    job: BatchJobModel,
    *,
    now: datetime | None = None,
) -> int:
    """在排队式 GPU 任务成功完成时发放 GPU 时配额奖励（调用方负责事务提交）。返回本次发放数量。"""
    if job.status != "succeeded":
        return 0
    if int(job.gpu_count or 0) <= 0:
        return 0

    settings = load_settings(db)
    reward_hours = int(settings.batch_job_reward_gpu_hours)
    if reward_hours <= 0:
        return 0

    ts = now or job.finished_at or datetime.now()
    min_runtime = int(settings.batch_job_reward_min_runtime_seconds)
    if min_runtime > 0:
        if job.started_at is None:
            return 0
        elapsed_seconds = (ts - job.started_at).total_seconds()
        if elapsed_seconds < min_runtime:
            return 0

    event_key = f"batch-reward-{job.id}"
    _lock_user_row(db, job.user_id)

    if db.query(GpuHourRewardModel).filter(GpuHourRewardModel.event_key == event_key).first():
        return 0

    d_key = current_date_key(ts)
    m_key = current_month_key(ts)
    daily_limit = int(settings.batch_job_reward_daily_limit)
    if daily_limit > 0:
        today_count = (
            db.query(func.count(GpuHourRewardModel.id))
            .filter(
                GpuHourRewardModel.user_id == job.user_id,
                GpuHourRewardModel.source == "batch_job_reward",
                GpuHourRewardModel.reward_date == d_key,
            )
            .scalar()
            or 0
        )
        if today_count >= daily_limit:
            return 0

    row = GpuHourRewardModel(
        user_id=job.user_id,
        month_key=m_key,
        reward_date=d_key,
        event_key=event_key,
        source="batch_job_reward",
        amount_hours=reward_hours,
        batch_job_id=job.id,
        reason=f"排队式 GPU 任务「{job.name}」成功完成奖励",
        created_at=ts,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        return 0
    return reward_hours


def adjust_user_gpu_hours(
    db,
    user: UserModel,
    delta_hours: int,
    *,
    reason: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """管理员手动增减用户本月 GPU 时配额（正数增加、负数扣减，仅影响当月）。"""
    if type(delta_hours) is not int or delta_hours == 0 or not -1_000_000 <= delta_hours <= 1_000_000:
        raise HTTPException(status_code=400, detail="调整量必须为 -1000000~1000000 之间的非零整数")
    ts = now or datetime.now()
    m_key = current_month_key(ts)
    d_key = current_date_key(ts)
    clean_reason = (reason or "").strip()[:256]
    if not clean_reason:
        clean_reason = (
            f"管理员手动增加本月配额 (+{delta_hours} GPU时)"
            if delta_hours > 0
            else f"管理员手动扣减本月配额 ({delta_hours} GPU时)"
        )

    _lock_user_row(db, user.id)
    row = GpuHourRewardModel(
        user_id=user.id,
        month_key=m_key,
        reward_date=d_key,
        event_key=f"admin-adjust-{user.id}-{uuid4().hex}",
        source="admin_adjust",
        amount_hours=delta_hours,
        reason=clean_reason,
        created_at=ts,
    )
    db.add(row)
    db.commit()
    summary = get_user_gpu_hours_summary(db, user, now=ts)
    return {
        "user_id": user.id,
        "delta_hours": delta_hours,
        "reason": clean_reason,
        "summary": summary,
    }
