import os
from datetime import datetime, timedelta
from typing import Optional
from jose import JWTError, jwt
from passlib.context import CryptContext
from fastapi import Cookie, HTTPException, status, Depends
from database import get_db_ctx

SECRET_KEY = os.environ["TOKTOW_SECRET_KEY"]
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 12

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_current_agent(token: Optional[str] = Cookie(None, alias="access_token")):
    if not token:
        raise HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": "/login"})
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub = payload.get("sub")
        if sub is None:
            raise HTTPException(status_code=303, headers={"Location": "/login"})
        agent_id: int = int(sub)
        if agent_id is None:
            raise HTTPException(status_code=303, headers={"Location": "/login"})
    except JWTError:
        raise HTTPException(status_code=303, headers={"Location": "/login"})

    with get_db_ctx() as conn:
        agent = conn.execute(
            "SELECT * FROM agents WHERE id = ? AND actif = 1", (agent_id,)
        ).fetchone()

    if not agent:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return dict(agent)


def require_role(*roles):
    def checker(agent=Depends(get_current_agent)):
        if agent["role"] not in roles:
            raise HTTPException(status_code=403, detail="Accès refusé")
        return agent
    return checker


def get_current_sms_agent(token: Optional[str] = Cookie(None, alias="sms_access_token")):
    if not token:
        raise HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": "/sms/login"})
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub = payload.get("sub")
        if sub is None:
            raise HTTPException(status_code=303, headers={"Location": "/sms/login"})
        agent_id: int = int(sub)
    except JWTError:
        raise HTTPException(status_code=303, headers={"Location": "/sms/login"})

    with get_db_ctx() as conn:
        agent = conn.execute(
            "SELECT * FROM agents WHERE id = ? AND actif = 1", (agent_id,)
        ).fetchone()

    if not agent:
        raise HTTPException(status_code=303, headers={"Location": "/sms/login"})
    return dict(agent)


def require_sms_role(*roles):
    def checker(agent=Depends(get_current_sms_agent)):
        if agent["role"] not in roles:
            raise HTTPException(status_code=403, detail="Accès refusé")
        return agent
    return checker
