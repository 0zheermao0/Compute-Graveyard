"""用户 GPU 时配额查询与每日签到 API"""
from fastapi import APIRouter, Depends, Query

from app.auth import get_current_user, get_current_user_or_personal
from app.database import get_db
from app.gpu_hours_service import get_user_gpu_hours_summary, perform_daily_checkin

router = APIRouter()


@router.get("/me")
def get_my_gpu_hours(
    include_ledger: bool = Query(default=False),
    user=Depends(get_current_user_or_personal),
    db=Depends(get_db),
):
    return get_user_gpu_hours_summary(db, user, include_ledger=include_ledger)


@router.post("/checkin")
def checkin_gpu_hours(
    user=Depends(get_current_user),
    db=Depends(get_db),
):
    return perform_daily_checkin(db, user)
