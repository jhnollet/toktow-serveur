import os
"""Click-to-call via Asterisk AMI"""
import socket
import re
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from auth import get_current_agent as get_current_user

router = APIRouter(prefix="/asterisk", tags=["asterisk"])

AMI_HOST   = "127.0.0.1"
AMI_PORT   = 5038
AMI_USER   = "toktow"
AMI_SECRET = os.environ["AMI_SECRET"]
CALLERID   = "Toktow <+3265111029>"

def tel_e164(t: str) -> str:
    t = re.sub(r'\D', '', t)
    if t.startswith('32') and len(t) >= 10:
        return '+' + t
    if t.startswith('0') and len(t) == 9:
        return '+32' + t[1:]
    if t.startswith('0') and len(t) == 10:
        return '+32' + t[1:]
    return '+32' + t.lstrip('0')

def ami_originate(agent_tel: str, prospect_tel: str, context: str = "from-internal") -> dict:
    """
    Click-to-call : Asterisk appelle l'agent d'abord,
    puis compose le prospect quand l'agent décroche.
    """
    agent_e164    = tel_e164(agent_tel)
    prospect_e164 = tel_e164(prospect_tel)

    cmd = (
        f"Action: Originate\r\n"
        f"Channel: PJSIP/{prospect_e164}@zadarma\r\n"
        f"Exten: {agent_e164}\r\n"
        f"Context: {context}\r\n"
        f"Priority: 1\r\n"
        f"CallerID: {CALLERID}\r\n"
        f"Timeout: 30000\r\n"
        f"Async: yes\r\n"
        f"Variable: AGENT_TEL={agent_e164}\r\n"
        f"\r\n"
    )

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect((AMI_HOST, AMI_PORT))
        banner = s.recv(1024).decode()

        login = (
            f"Action: Login\r\n"
            f"Username: {AMI_USER}\r\n"
            f"Secret: {AMI_SECRET}\r\n"
            f"\r\n"
        )
        s.send(login.encode())
        resp = s.recv(1024).decode()
        if "Success" not in resp:
            return {"ok": False, "error": "AMI login failed"}

        s.send(cmd.encode())
        resp2 = s.recv(1024).decode()
        s.close()

        if "Success" in resp2 or "Queued" in resp2:
            return {"ok": True, "agent": agent_e164, "prospect": prospect_e164}
        return {"ok": False, "error": resp2}

    except Exception as e:
        return {"ok": False, "error": str(e)}


class CallRequest(BaseModel):
    prospect_tel: str
    agent_tel: str

@router.post("/call")
async def click_to_call(req: CallRequest, user=Depends(get_current_user)):
    if not req.prospect_tel or not req.agent_tel:
        raise HTTPException(400, "prospect_tel et agent_tel requis")
    result = ami_originate(req.agent_tel, req.prospect_tel)
    if not result["ok"]:
        raise HTTPException(500, result.get("error", "Erreur Asterisk"))
    return result

@router.get("/status")
async def ami_status(user=Depends(get_current_user)):
    """Vérifie que l'AMI répond"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect((AMI_HOST, AMI_PORT))
        banner = s.recv(256).decode()
        s.close()
        return {"ok": True, "banner": banner.strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}
