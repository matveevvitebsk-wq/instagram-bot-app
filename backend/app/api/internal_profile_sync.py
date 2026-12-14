"""Internal endpoint to start non-blocking Instagram user-profile refreshes."""
from __future__ import annotations
import hmac
import logging
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from app.core.config import get_settings
from app.core.supabase import get_supabase
from app.services.instagram_followers import FollowerCheckError, check_user_follows_account, resolve_ig_account

router = APIRouter()
logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)

class ProfileSyncJobRequest(BaseModel):
    page_id: str = Field(..., min_length=1, max_length=255)
    target_igsids: list[str] = Field(..., min_length=1, max_length=50)

async def _run_profile_sync(page_id: str, target_igsids: list[str]) -> None:
    """Fetch user profile fields in background. MediaHave result delivery is stage 3."""
    sb = get_supabase()
    try:
        account = resolve_ig_account(sb, instagram_account_id=page_id)
        # This integration is IGAA-only: never fall back to a Facebook token.
        if not str(account.get("access_token") or "").strip():
            logger.warning("Profile sync skipped: IGAA token unavailable page_id=%s", page_id)
            return
    except FollowerCheckError as exc:
        logger.warning("Profile sync account unavailable code=%s page_id=%s", exc.error_code, page_id)
        return
    for igsid in target_igsids:
        try:
            result = await check_user_follows_account(sb, target_igsid=igsid, instagram_account_id=page_id)
            logger.info("Instagram profile refreshed page_id=%s ok=%s", page_id, bool(result.get("ok")))
        except FollowerCheckError as exc:
            logger.info("Instagram profile unavailable page_id=%s code=%s retryable=%s", page_id, exc.error_code, exc.retryable)
        except Exception:
            logger.exception("Unexpected Instagram profile refresh failure page_id=%s", page_id)

@router.post("/profile-sync/jobs", status_code=status.HTTP_202_ACCEPTED)
async def start_profile_sync_job(
    body: ProfileSyncJobRequest,
    background_tasks: BackgroundTasks,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
):
    expected = get_settings().MEDIAHAVE_PROFILE_SYNC_SECRET
    supplied = credentials.credentials if credentials else ""
    if not expected:
        raise HTTPException(status_code=503, detail="Profile sync service is not configured")
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Invalid service credential")
    ids = list(dict.fromkeys(value.strip() for value in body.target_igsids))
    if any(not value.isdigit() or len(value) < 5 for value in ids):
        raise HTTPException(status_code=422, detail="Only numeric Instagram-scoped IDs are accepted")
    background_tasks.add_task(_run_profile_sync, body.page_id.strip(), ids)
    return {"accepted": True, "count": len(ids)}
