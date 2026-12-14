"""Internal endpoint to start non-blocking Instagram user-profile refreshes."""
from __future__ import annotations
import hmac
import logging
import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from app.core.config import get_settings
from app.core.supabase import get_supabase
from app.services.instagram_followers import FollowerCheckError, fetch_follow_profile, resolve_ig_account, select_graph_credentials

router = APIRouter()
logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)

class ProfileSyncJobRequest(BaseModel):
    page_id: str = Field(..., min_length=1, max_length=255)
    target_igsids: list[str] = Field(..., min_length=1, max_length=50)

async def _run_profile_sync(page_id: str, target_igsids: list[str]) -> None:
    """Fetch an Instagram user profile and deliver it to MediaHave."""
    sb = get_supabase()
    try:
        account = resolve_ig_account(sb, instagram_account_id=page_id)
        # IGAA-only. Never use Facebook or Unified Login credentials.
        token = str(account.get("access_token") or "").strip()
        if not token:
            logger.warning("Profile sync skipped: IGAA token unavailable page_id=%s", page_id)
            return
        host, token, token_kind = select_graph_credentials({**account, "facebook_access_token": None})
        if token_kind != "igaa":
            logger.warning("Profile sync skipped: non-IGAA credentials page_id=%s", page_id)
            return
    except FollowerCheckError as exc:
        logger.warning("Profile sync account unavailable code=%s page_id=%s", exc.error_code, page_id)
        return
    for igsid in target_igsids:
        try:
            profile = await fetch_follow_profile(host=host, token=token, target_igsid=igsid, require_follow_status=False)
            username = str(profile.get("username") or "").strip()
            if not username:
                logger.info("Instagram profile has no username page_id=%s", page_id)
                continue
            settings = get_settings()
            callback_url = settings.MEDIAHAVE_PROFILE_SYNC_URL.strip()
            if not callback_url:
                logger.error("MediaHave profile callback URL is not configured")
                return
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    callback_url,
                    headers={"Authorization": f"Bearer {settings.MEDIAHAVE_PROFILE_SYNC_SECRET}"},
                    json={
                        "pageId": page_id,
                        "instagramId": igsid,
                        "username": username,
                        "fullName": profile.get("name") or None,
                        "profilePictureUrl": profile.get("profile_pic") or None,
                        "isFollower": profile.get("is_user_follow_business") if isinstance(profile.get("is_user_follow_business"), bool) else None,
                        "followerCount": profile.get("follower_count") if isinstance(profile.get("follower_count"), int) else None,
                    },
                )
            if response.status_code >= 300:
                logger.warning("MediaHave profile callback failed status=%s page_id=%s", response.status_code, page_id)
            else:
                logger.info("Instagram profile delivered to MediaHave page_id=%s", page_id)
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
