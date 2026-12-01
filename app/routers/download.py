"""/app: the page a phone opens to install the Gateway app (QR code + download)."""
from __future__ import annotations

import html
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from .. import apk
from ..config import get_settings

router = APIRouter(tags=["gateway app download"])
STATIC = Path(__file__).resolve().parent.parent / "static"


def _base(request: Request) -> str:
    return (get_settings().public_url or str(request.base_url)).rstrip("/")


@router.get("/app", include_in_schema=False)
def app_page(request: Request):
    """Public: the APK is not a secret, and pairing still needs a code from the console."""
    base = _base(request)
    a = apk.info()
    page = (STATIC / "app.html").read_text(encoding="utf-8")
    size = f"{a['size'] / (1024 * 1024):.1f} MB" if a else ""
    when = (a.get("uploaded_at") or "")[:10] if a else ""
    return HTMLResponse(
        page.replace("{{QR}}", apk.qr_svg(f"{base}/app"))
            .replace("{{PAGE_URL}}", html.escape(f"{base}/app"))
            .replace("{{APK_URL}}", html.escape(f"{base}/app/{apk.FILENAME}"))
            .replace("{{SERVER}}", html.escape(base))
            .replace("{{HAS_APK}}", "1" if a else "")
            .replace("{{SIZE}}", html.escape(size))
            .replace("{{DATE}}", html.escape(when))
            .replace("{{SHA}}", html.escape((a or {}).get("sha256", "")[:16])),
        headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})


@router.get(f"/app/{apk.FILENAME}", include_in_schema=False)
def app_file():
    if apk.info() is None:
        raise HTTPException(404, "no Gateway app uploaded yet: the console's Phones → Gateway app")
    return FileResponse(apk.path(), media_type=apk.MEDIA_TYPE, filename=apk.FILENAME,
                        headers={"Cache-Control": "no-cache"})


@router.get("/app/qr.svg", include_in_schema=False)
def app_qr(request: Request):
    return Response(apk.qr_svg_file(f"{_base(request)}/app"), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-cache"})
