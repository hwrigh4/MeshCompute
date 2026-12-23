"""Serve the provider console from the controller origin, including in wheel installs."""
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

ASSETS = Path(__file__).resolve().parents[1] / "dashboard"
assets = StaticFiles(directory=ASSETS)
router = APIRouter(include_in_schema=False)


@router.get("/")
@router.get("/dashboard")
def dashboard():
    return FileResponse(ASSETS.with_suffix(".html"), headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            "default-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'none'"
        ),
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
    })
