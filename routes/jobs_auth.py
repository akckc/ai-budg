"""Shared-secret guard for POST /jobs/* (DA v1.2 #2: cron calls these).

Fails closed: if JOBS_TOKEN is not configured, every /jobs request is
refused with 503. Otherwise the X-Jobs-Token header must match it.
"""
import hmac
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Header, HTTPException

ENV_VAR = "JOBS_TOKEN"
HEADER = "X-Jobs-Token"
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def require_jobs_token(x_jobs_token: str | None = Header(default=None, alias=HEADER)):
    if _ENV_FILE.exists():
        load_dotenv(_ENV_FILE, override=False)
    expected = os.environ.get(ENV_VAR, "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail=f"{ENV_VAR} is not configured on the server; /jobs endpoints are disabled.",
        )
    supplied = (x_jobs_token or "").encode("utf-8")
    if not hmac.compare_digest(supplied, expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail=f"Missing or invalid {HEADER} header.")
