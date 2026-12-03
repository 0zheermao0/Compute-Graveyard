"""认证：JWT、密码哈希"""
import hashlib
from datetime import datetime, timedelta
from typing import Optional

from jose import JWTError, jwt
from passlib.context import CryptContext
from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from app.config import JWT_SECRET
from app.database import get_db

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24h

# 使用 pbkdf2_sha256 避免 bcrypt 在 Docker 中的兼容性问题
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")
security = HTTPBearer(auto_error=False)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now() + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, JWT_SECRET, algorithm=ALGORITHM)


def decode_token(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[ALGORITHM])
    except JWTError:
        return None


# 同步 SQLAlchemy 查询必须由 FastAPI 在线程池中执行，不能阻塞事件循环等连接。
def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security), db=Depends(get_db)):
    from app.database_models import UserModel

    if not credentials:
        raise HTTPException(status_code=401, detail="未提供认证信息")
    payload = decode_token(credentials.credentials)
    if not payload or "sub" not in payload:
        raise HTTPException(status_code=401, detail="无效的认证信息")
    username = payload["sub"]

    user = db.query(UserModel).filter(UserModel.username == username).first()
    if not user:
        raise HTTPException(status_code=401, detail="用户不存在")
    return user


def get_personal_user(credentials: HTTPAuthorizationCredentials = Depends(security), db=Depends(get_db)):
    from app.database_models import PersonalTokenModel, UserModel

    if not credentials or credentials.scheme.lower() != "bearer" or not credentials.credentials.startswith("cgpat_"):
        raise HTTPException(status_code=401, detail="无效的个人 API 凭据")
    digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    row = db.query(PersonalTokenModel).filter(PersonalTokenModel.token_hash == digest).first()
    if not row or row.revoked_at or row.expires_at <= datetime.now():
        raise HTTPException(status_code=401, detail="无效的个人 API 凭据")
    user = db.get(UserModel, row.user_id)
    if not user or (not user.approved and user.role != "admin"):
        raise HTTPException(status_code=401, detail="无效的个人 API 凭据")
    return user


def get_current_user_or_personal(credentials: HTTPAuthorizationCredentials = Depends(security), db=Depends(get_db)):
    """仅用于明确允许个人 Token 的资源查询及申请接口。"""
    if credentials and credentials.credentials.startswith("cgpat_"):
        return get_personal_user(credentials, db)
    return get_current_user(credentials, db)


def get_current_admin(user=Depends(get_current_user)):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
