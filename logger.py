from database import get_db_ctx
from fastapi import Request


def get_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "?"


def log_action(agent_id: int, action: str, ip: str,
               prospect_id=None, nom_agence=None, details=None):
    try:
        with get_db_ctx() as conn:
            conn.execute("""
                INSERT INTO logs_actions
                    (agent_id, action, prospect_id, nom_agence, details, ip_address)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (agent_id, action, prospect_id, nom_agence, details, ip))
    except Exception:
        pass  # logging ne doit jamais bloquer l'application
