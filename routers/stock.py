import io
import csv
from fastapi import APIRouter, Request, Depends, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from auth import require_role
from database import get_db_ctx
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

router = APIRouter(prefix="/stock")
templates = Jinja2Templates(directory="templates")


@router.get("", response_class=HTMLResponse)
async def stock_page(request: Request, agent=Depends(require_role("admin"))):
    with get_db_ctx() as conn:
        stats = {}
        stats["total"] = conn.execute("SELECT COUNT(*) as c FROM prospects").fetchone()["c"]
        stats["non_ok"] = conn.execute(
            "SELECT COUNT(*) as c FROM prospects WHERE statut_email='non_ok_envoi_mail'"
        ).fetchone()["c"]
        stats["ok"] = conn.execute(
            "SELECT COUNT(*) as c FROM prospects WHERE statut_email='ok_envoi_mail'"
        ).fetchone()["c"]
        stats["distribues"] = conn.execute(
            "SELECT COUNT(DISTINCT prospect_id) as c FROM campagne_prospects"
        ).fetchone()["c"]

        prospects = conn.execute("""
            SELECT id, nom_agence, ville, province, telephone, email, statut_email,
                   email_envoye_at, hellovecard_url, source
            FROM prospects ORDER BY created_at DESC LIMIT 200
        """).fetchall()

    return templates.TemplateResponse("stock.html", {
        "request": request,
        "agent": agent,
        "stats": stats,
        "prospects": [dict(p) for p in prospects],
    })


@router.post("/import")
async def import_prospects(
    request: Request,
    file: UploadFile = File(...),
    agent=Depends(require_role("admin")),
):
    filename = file.filename.lower()
    content = await file.read()
    imported = 0
    errors = []

    try:
        if filename.endswith(".csv"):
            rows = _parse_csv(content)
        elif filename.endswith((".xlsx", ".xls")):
            rows = _parse_xlsx(content)
        else:
            return JSONResponse({"ok": False, "msg": "Format non supporté (CSV ou XLSX)"})

        with get_db_ctx() as conn:
            for i, row in enumerate(rows):
                try:
                    conn.execute("""
                        INSERT INTO prospects (
                            nom_agence, nom_contact, prenom_contact, fonction_contact,
                            adresse, ville, code_postal, province, telephone,
                            profil_tel_mobile,
                            email, website, place_id, google_rating, review_count,
                            review_link, hellovecard_url, source, statut_email
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """, (
                        row.get("nom_agence") or row.get("AGENCE") or row.get("Nom agence") or row.get("agency_name") or "",
                        row.get("nom_contact") or row.get("DIRIGEANT") or row.get("Nom contact") or "",
                        row.get("prenom_contact") or row.get("Prénom") or "",
                        row.get("fonction_contact") or row.get("Fonction") or "",
                        row.get("adresse") or row.get("Adresse") or "",
                        row.get("ville") or row.get("Ville") or "",
                        row.get("code_postal") or row.get("Code postal") or "",
                        row.get("province") or row.get("Province") or "",
                        row.get("telephone") or row.get("FIXE") or row.get("Téléphone") or row.get("Tel") or "",
                        row.get("profil_tel_mobile") or row.get("MOBILE") or "",
                        row.get("email") or row.get("EMAIL") or row.get("Email") or "",
                        row.get("website") or row.get("Website") or row.get("Site web") or "",
                        row.get("place_id") or row.get("Place ID") or "",
                        _safe_float(row.get("google_rating") or row.get("Note Google")),
                        _safe_int(row.get("review_count") or row.get("Nb avis")),
                        (lambda _l: _l if _l[:4].lower() == "http" else "")(str(row.get("review_link") or row.get("Lien avis") or "")),
                        row.get("hellovecard_url") or row.get("LIEN_OFFRE") or row.get("HelloVecard URL") or "",
                        row.get("source") or "import",
                        "ok_envoi_mail",
                    ))
                    imported += 1
                except Exception as e:
                    errors.append(f"Ligne {i+2}: {str(e)}")

        return JSONResponse({
            "ok": True,
            "msg": f"{imported} prospects importés",
            "errors": errors[:10],
        })
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


def _parse_csv(content: bytes) -> list:
    text = content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return list(reader)


def _parse_xlsx(content: bytes) -> list:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(content))
    ws = wb.active
    headers = [str(cell.value or "").strip() for cell in ws[1]]
    rows = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        rows.append({headers[i]: (str(v).strip() if v is not None else "") for i, v in enumerate(row)})
    return rows


def _safe_float(v):
    try:
        return float(str(v).replace(",", ".")) if v else None
    except Exception:
        return None


def _safe_int(v):
    try:
        return int(float(str(v))) if v else None
    except Exception:
        return None


@router.post("/envoyer-emails")
async def envoyer_emails(
    request: Request,
    batch_size: int = Form(50),
    agent=Depends(require_role("admin")),
):
    """Envoie les emails en batch aux prospects non_ok_envoi_mail."""
    with get_db_ctx() as conn:
        config = {row["cle"]: row["valeur"] for row in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}
        prospects = conn.execute("""
            SELECT id, nom_agence, email, hellovecard_url
            FROM prospects
            WHERE statut_email='non_ok_envoi_mail' AND email != ''
            ORDER BY created_at
            LIMIT ?
        """, (batch_size,)).fetchall()

    sent = 0
    errors = []
    for p in prospects:
        try:
            subject = f"Votre profil digital — {p['nom_agence']}"
            body = f"""Bonjour,

Nous avons créé un profil digital HelloVecard pour votre agence.

Consultez-le ici : {p['hellovecard_url'] or 'https://hellovecard.com'}

Nous vous contacterons prochainement pour vous présenter nos solutions.

Cordialement,
L'équipe HelloVecard Belgium
"""
            from routers.call1 import _send_email
            _send_email(config, p["email"], subject, body)

            with get_db_ctx() as conn:
                conn.execute("""
                    UPDATE prospects SET statut_email='ok_envoi_mail', email_envoye_at=CURRENT_TIMESTAMP
                    WHERE id=?
                """, (p["id"],))
            sent += 1
        except Exception as e:
            errors.append(f"{p['nom_agence']}: {str(e)}")

    return JSONResponse({
        "ok": True,
        "msg": f"{sent} emails envoyés",
        "errors": errors[:10],
    })


@router.post("/marquer-ok-email")
async def marquer_ok_email(
    prospect_ids: str = Form(...),
    agent=Depends(require_role("admin")),
):
    """Marque manuellement des prospects comme ok_envoi_mail."""
    ids = [int(x) for x in prospect_ids.split(",") if x.strip().isdigit()]
    if not ids:
        return JSONResponse({"ok": False, "msg": "Aucun ID fourni"})

    with get_db_ctx() as conn:
        placeholders = ",".join("?" * len(ids))
        conn.execute(f"""
            UPDATE prospects SET statut_email='ok_envoi_mail', email_envoye_at=CURRENT_TIMESTAMP
            WHERE id IN ({placeholders})
        """, ids)

    return JSONResponse({"ok": True, "msg": f"{len(ids)} prospects mis à jour"})


@router.post("/supprimer")
async def supprimer_prospect(
    prospect_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        conn.execute("DELETE FROM prospects WHERE id=?", (prospect_id,))
    return JSONResponse({"ok": True})
