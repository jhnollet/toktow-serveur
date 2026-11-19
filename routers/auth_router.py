from fastapi import APIRouter, Request, Form, Response, Cookie, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from auth import verify_password, create_access_token, get_current_agent
from database import get_db_ctx
from logger import log_action, get_ip
from typing import Optional
from jose import JWTError, jwt
import os

router = APIRouter()
templates = Jinja2Templates(directory="templates")

_SECRET_KEY = os.environ.get("TOKTOW_SECRET_KEY", "")
_ALGORITHM = "HS256"


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})


@router.post("/login")
async def login(
    request: Request,
    response: Response,
    email: str = Form(...),
    password: str = Form(...),
):
    with get_db_ctx() as conn:
        candidates = conn.execute(
            "SELECT * FROM agents WHERE LOWER(email) = ? AND actif = 1", (email.lower(),)
        ).fetchall()

    agent = None
    for c in candidates:
        if verify_password(password, c["mot_de_passe"]):
            agent = dict(c)
            break

    if not agent:
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Email ou mot de passe incorrect"},
            status_code=401,
        )

    log_action(agent["id"], "login", get_ip(request),
               details=f"role={agent['role']}")

    token = create_access_token({"sub": str(agent["id"])})
    role = agent["role"]

    redirect_map = {
        "admin": "/recap-john",
        "superviseur": "/call1/recap",
        "agent": "/call1/prod",
        "onboarding": "/call3/prod",
        "partenaire": "/partenaire/agenda",
        "sms_agent": "/sms/inbox",
        "sms_manager": "/sms/inbox",
        "preparateur": "/dossiers",
    }
    dest = redirect_map.get(role, "/call1/prod")

    resp = RedirectResponse(url=dest, status_code=303)
    resp.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        max_age=43200,
        samesite="lax",
        secure=True,
    )
    # Le module SMS (toktow_sms.py, require_sms_role -> get_current_sms_agent) exige son propre
    # cookie "sms_access_token" — sans ca, un agent sms_agent/sms_manager connecte via CE login
    # racine (www.toktow.net) est renvoye vers /sms/login des qu'il ouvre /sms/inbox, meme avec
    # un compte valide (bug reel confirme le 03/08/2026, cf. capture "Acces refuse" chez Ludvine).
    # Meme JWT (create_access_token importe du meme module auth), donc reutilisable tel quel.
    if role in ("sms_agent", "sms_manager"):
        resp.set_cookie(
            key="sms_access_token",
            value=token,
            httponly=True,
            max_age=43200,
            samesite="lax",
            secure=True,
        )
    return resp


@router.get("/logout")
async def logout(request: Request, access_token: Optional[str] = Cookie(None)):
    if access_token:
        try:
            payload = jwt.decode(access_token, _SECRET_KEY, algorithms=[_ALGORITHM])
            agent_id = int(payload.get("sub", 0))
            if agent_id:
                log_action(agent_id, "logout", get_ip(request))
        except Exception:
            pass
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie("access_token")
    return resp


@router.post("/api/heartbeat")
async def heartbeat(agent=Depends(get_current_agent)):
    with get_db_ctx() as conn:
        conn.execute(
            "UPDATE agents SET last_seen = CURRENT_TIMESTAMP WHERE id = ?",
            (agent["id"],)
        )
    return JSONResponse({"ok": True})
