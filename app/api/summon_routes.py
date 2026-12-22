"""Compatibility endpoints for installed clients."""
import asyncio

from fastapi import APIRouter, Depends

from app.api.chat_routes import get_current_user, TokenData
from app.services import owner_summon

router = APIRouter(prefix="/summon", tags=["summon"])


@router.get("/active")
async def active(current_user: TokenData = Depends(get_current_user)):
    # Old dashboards ring every three seconds for every open row.
    # Ordinary notifications must never enter that channel.
    return {"summons": []}


@router.post("/{summon_id}/answer")
async def answer(summon_id: str, current_user: TokenData = Depends(get_current_user)):
    """The owner reacted (tapped the notification, pressed the banner): the ringing stops."""
    s = await asyncio.to_thread(owner_summon.read, summon_id)
    if not s or s.get("user_id") != current_user.user_id:
        return {"success": False}
    await asyncio.to_thread(owner_summon.answer, summon_id, "tap")
    return {"success": True}
