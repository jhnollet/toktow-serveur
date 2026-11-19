import time
import json
import base64
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256

from eloise_db import get_eloise_db

# Notifications push natives iOS (app wrapper Capacitor "Eloise") via APNs.
# Meme cle Auth Key que HelloPass (portee "Equipe ciblee / Tous les sujets" =
# valable pour n'importe quel bundle ID de l'equipe Apple Developer, pas besoin
# d'en recreer une dediee) - voir project_eloise_app_ios_standalone.
APNS_KEY_ID = "68DNT6Q988"
APNS_TEAM_ID = "AZG87FDM6M"
APNS_BUNDLE_ID = "com.eloise.app"
APNS_KEY_PATH = Path(__file__).parent / "data" / "apns_auth_key_eloise.p8"

_jwt_cache = {"token": None, "at": 0}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _build_jwt() -> str:
    # Le jeton APNs est valide jusqu'a 1h - on le reutilise pour eviter de heurter
    # la limite de frequence de creation de jetons cote Apple.
    if _jwt_cache["token"] and (time.time() - _jwt_cache["at"]) < 1800:
        return _jwt_cache["token"]

    if not APNS_KEY_PATH.is_file():
        raise RuntimeError(f"Cle APNs manquante : {APNS_KEY_PATH}")

    header = _b64url(json.dumps({"alg": "ES256", "kid": APNS_KEY_ID}).encode())
    payload = _b64url(json.dumps({"iss": APNS_TEAM_ID, "iat": int(time.time())}).encode())
    signing_input = f"{header}.{payload}".encode()

    private_key = serialization.load_pem_private_key(APNS_KEY_PATH.read_bytes(), password=None)
    der_signature = private_key.sign(signing_input, ec.ECDSA(SHA256()))

    # APNs (JOSE/ES256) exige la signature "raw" R||S (64 octets pour P-256), pas le
    # format DER que produit .sign() - decode_dss_signature fait cette conversion.
    r, s = decode_dss_signature(der_signature)
    raw_signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")

    token = f"{signing_input.decode()}.{_b64url(raw_signature)}"
    _jwt_cache["token"] = token
    _jwt_cache["at"] = time.time()
    return token


def _send_raw(device_token: str, payload: dict) -> dict:
    jwt_token = _build_jwt()
    url = f"https://api.push.apple.com/3/device/{device_token}"
    headers = {
        "authorization": f"bearer {jwt_token}",
        "apns-topic": APNS_BUNDLE_ID,
        "apns-push-type": "alert",
        "apns-priority": "10",
        "content-type": "application/json",
    }
    try:
        r = httpx.post(url, headers=headers, content=json.dumps(payload), http2=True, timeout=15)
        return {"ok": r.status_code == 200, "status": r.status_code, "body": r.text}
    except httpx.HTTPError as e:
        return {"ok": False, "status": 0, "body": str(e)}


def send_apns_to_commerce(commerce_id: int, title: str, body: str, url: str = None) -> dict:
    """Envoie une notification push a tous les appareils iOS enregistres pour ce
    commerce (table push_tokens_ios). Best-effort : les tokens morts (400/410)
    sont supprimes automatiquement au passage."""
    with get_eloise_db() as db:
        rows = db.execute(
            "SELECT device_token FROM push_tokens_ios WHERE commerce_id=?", (commerce_id,)
        ).fetchall()
        tokens = [row["device_token"] for row in rows]

        if not tokens:
            return {"ok": True, "total": 0, "sent": 0, "failed": 0, "pruned": 0}

        payload = {
            "aps": {"alert": {"title": title, "body": body}, "sound": "default"},
            "url": url or "/eloise/app",
        }

        sent = failed = pruned = 0
        for token in tokens:
            r = _send_raw(token, payload)
            if r["ok"]:
                sent += 1
            else:
                failed += 1
                if r["status"] in (400, 410):
                    db.execute("DELETE FROM push_tokens_ios WHERE device_token=?", (token,))
                    pruned += 1

        return {"ok": True, "total": len(tokens), "sent": sent, "failed": failed, "pruned": pruned}
