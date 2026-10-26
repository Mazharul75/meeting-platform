"""Called by the transcription worker (not by browsers) to report its current public address."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.security import ratelimit
from app.services import audit, worker_registry

router = APIRouter()


class WorkerRegistration(BaseModel):
    url: str = Field(max_length=worker_registry.MAX_URL_LENGTH)


@router.post("/api/transcription-worker/register", response_model=None)
async def register_worker(
    body: WorkerRegistration,
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Authenticated with TRANSCRIPTION_WORKER_TOKEN (bearer), so it is exempt from the cookie
    CSRF check. Refused entirely while no token is configured."""
    ratelimit.enforce(f"worker-register:{ratelimit.client_ip(request)}", 30, 3600)
    if not worker_registry.token_matches((authorization or "").removeprefix("Bearer ").strip()):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not worker_registry.valid_worker_url(body.url):
        return JSONResponse({"error": "invalid_url"}, status_code=400)
    if await worker_registry.save_url(db, body.url):
        await audit.log(
            db,
            "transcription.worker_registered",
            request=request,
            details={"worker_host": worker_registry.worker_host(body.url)},
        )
    await db.commit()
    return JSONResponse({"status": "ok"})
