from datetime import datetime, timezone
from typing import List, Optional
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.app.core.deps import get_current_user
from backend.app.core.database import get_database
from backend.app.schemas.notification import (
    NotificationResponse,
    NotificationsListResponse,
    PushTokenRequest,
)

router = APIRouter()


@router.get("", response_model=NotificationsListResponse)
async def list_notifications(
    limit: int = Query(50, ge=1, le=100),
    unread_only: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """List in-app notifications for the logged in user."""
    db = get_database()
    user_id_str = str(current_user["_id"])

    query: dict = {"user_id": user_id_str, "is_cleared": {"$ne": True}}
    if unread_only:
        query["is_read"] = False

    total = await db.notifications.count_documents({"user_id": user_id_str, "is_cleared": {"$ne": True}})
    unread = await db.notifications.count_documents({"user_id": user_id_str, "is_read": False, "is_cleared": {"$ne": True}})

    docs = await db.notifications.find(query).sort("created_at", -1).limit(limit).to_list(length=limit)

    items = [
        NotificationResponse(
            id=str(d["_id"]),
            user_id=d["user_id"],
            title=d["title"],
            body=d["body"],
            notification_type=d.get("notification_type", "system"),
            entity_type=d.get("entity_type"),
            entity_id=d.get("entity_id"),
            is_read=d.get("is_read", False),
            created_at=d.get("created_at") or datetime.now(timezone.utc),
        )
        for d in docs
    ]

    return NotificationsListResponse(
        items=items,
        total=total,
        unread_count=unread,
    )


@router.post("/{notification_id}/read", status_code=status.HTTP_200_OK)
async def mark_notification_as_read(
    notification_id: str,
    current_user: dict = Depends(get_current_user),
):
    db = get_database()
    user_id_str = str(current_user["_id"])

    query = {"_id": ObjectId(notification_id) if ObjectId.is_valid(notification_id) else None, "user_id": user_id_str}
    res = await db.notifications.update_one(query, {"$set": {"is_read": True}})
    if res.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found.")
    return {"message": "Notification marked as read."}


@router.post("/read-all", status_code=status.HTTP_200_OK)
async def mark_all_notifications_as_read(
    current_user: dict = Depends(get_current_user),
):
    db = get_database()
    user_id_str = str(current_user["_id"])
    await db.notifications.update_many(
        {"user_id": user_id_str, "is_cleared": {"$ne": True}},
        {"$set": {"is_read": True, "is_cleared": True}},
    )
    return {"message": "All notifications marked as read and cleared.", "detail": "All notifications marked as read and cleared."}


@router.post("/push-token", status_code=status.HTTP_200_OK)
async def register_push_token(
    payload: PushTokenRequest,
    current_user: dict = Depends(get_current_user),
):
    """Register Expo push token for user device."""
    db = get_database()
    user_id_str = str(current_user["_id"])
    now = datetime.now(timezone.utc)

    token_val = payload.get_token()
    await db.push_tokens.update_one(
        {"user_id": user_id_str, "device_id": payload.device_id or "default-device"},
        {
            "$set": {
                "token": token_val,
                "platform": payload.platform,
                "updated_at": now,
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )

    return {"message": "Push token registered successfully.", "detail": "Push token registered successfully"}


@router.delete("/push-token", status_code=status.HTTP_200_OK)
async def unregister_push_token(
    device_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Remove registered Expo push token(s) on logout so notifications stop on this device."""
    db = get_database()
    user_id_str = str(current_user["_id"])
    query: dict = {
        "$or": [
            {"user_id": user_id_str},
            {"user_id": ObjectId(user_id_str) if ObjectId.is_valid(user_id_str) else None},
        ]
    }
    if device_id:
        query["device_id"] = device_id
    delete_many_fn = getattr(db.push_tokens, "delete_many", None)
    if callable(delete_many_fn):
        await delete_many_fn(query)
    else:
        await db.push_tokens.delete_one(query)
    return {"message": "Push token removed."}
