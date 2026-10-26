from fastapi import APIRouter
from fastapi.responses import RedirectResponse

router = APIRouter()


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> RedirectResponse:
    # Browsers ask for /favicon.ico on their own (downloads, plain JSON pages); point them at the icon.
    return RedirectResponse("/static/img/favicon.svg", status_code=301)
