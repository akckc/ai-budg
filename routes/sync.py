from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from routes.dashboard import templates
from routes.jobs_auth import require_jobs_token
from services.balance_service import get_starting_balance
from services.digest_service import send_morning_digest
from services.simplefin_mapping_service import get_mapping_page, save_mapping
from services.simplefin_sync_service import run_sync

router = APIRouter()

# Every route on this router requires X-Jobs-Token (see routes/jobs_auth.py).
jobs_router = APIRouter(prefix="/jobs", dependencies=[Depends(require_jobs_token)])


@jobs_router.post("/simplefin-sync")
def simplefin_sync_job():
    return JSONResponse(run_sync())


@jobs_router.post("/morning-digest")
def morning_digest_job(force: bool = False):
    return JSONResponse(send_morning_digest(force=force))


@router.get("/sync/simplefin/accounts", response_class=HTMLResponse)
def simplefin_accounts_page(request: Request):
    return templates.TemplateResponse(request, "simplefin_accounts.html", get_mapping_page())


@router.post("/sync/simplefin/map")
def simplefin_map(
    sf_account_id: str = Form(...),
    target: str = Form(...),
    sync_start_date: str = Form(...),
    include_in_safe_to_spend: str | None = Form(None),
    new_name: str = Form(""),
    new_account_type: str = Form(""),
    institution: str = Form(""),
):
    result = save_mapping(
        sf_account_id=sf_account_id,
        target=target,
        sync_start_date=sync_start_date,
        include_in_safe_to_spend=include_in_safe_to_spend is not None,
        new_name=new_name,
        new_account_type=new_account_type,
        institution=institution,
    )
    return JSONResponse(result, status_code=200 if result["ok"] else 400)


@router.get("/balances")
def balances():
    """Read-only debug view of the Safe-to-Spend starting balance."""
    return get_starting_balance()
