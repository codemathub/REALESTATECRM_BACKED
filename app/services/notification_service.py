import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional
from bson import ObjectId
import httpx
from motor.motor_asyncio import AsyncIOMotorDatabase

logger = logging.getLogger("estateflow.notifications")
EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"


def _schedule_background_push(coro) -> None:
    """Fire-and-forget push dispatch so API requests never block on Expo network calls."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(coro)
    except RuntimeError:
        # No active event loop (e.g. sync unit test teardown)
        coro.close()


def _build_push_data(
    notification_id: Optional[str],
    notification_type: str,
    entity_type: Optional[str],
    entity_id: Optional[str],
) -> Dict[str, str]:
    data: Dict[str, str] = {"notification_type": notification_type}
    if notification_id:
        data["notification_id"] = notification_id
    if entity_type:
        data["entity_type"] = entity_type
    if entity_id:
        data["entity_id"] = entity_id
        if entity_type in ("task", "directive"):
            data["task_id"] = entity_id
    return data


async def _lookup_tokens_for_users(db: AsyncIOMotorDatabase, user_ids: List[str]) -> Dict[str, List[str]]:
    """Fetch active Expo push tokens grouped by user_id."""
    if not user_ids:
        return {}
    or_terms: List[dict] = [{"user_id": {"$in": user_ids}}]
    obj_ids = [ObjectId(uid) for uid in user_ids if ObjectId.is_valid(uid)]
    if obj_ids:
        or_terms.append({"user_id": {"$in": obj_ids}})

    cursor = db.push_tokens.find({"$or": or_terms})
    docs = await cursor.to_list(length=500)
    by_user: Dict[str, List[str]] = {}
    for t in docs:
        tok = t.get("token")
        uid = str(t.get("user_id", ""))
        if tok and uid:
            by_user.setdefault(uid, []).append(tok)
    return by_user


async def create_in_app_notification(
    db: AsyncIOMotorDatabase,
    user_id: str,
    title: str,
    body: str,
    notification_type: str,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
) -> dict:
    """Insert notification into MongoDB and dispatch push asynchronously."""
    now = datetime.now(timezone.utc)
    uid_str = str(user_id)
    doc = {
        "user_id": uid_str,
        "title": title,
        "body": body,
        "notification_type": notification_type,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "is_read": False,
        "created_at": now,
    }
    result = await db.notifications.insert_one(doc)
    doc["_id"] = result.inserted_id

    tokens_map = await _lookup_tokens_for_users(db, [uid_str])
    tokens = tokens_map.get(uid_str, [])
    if tokens:
        payload_data = _build_push_data(str(doc["_id"]), notification_type, entity_type, entity_id)
        _schedule_background_push(
            send_expo_push_notifications(
                tokens=tokens,
                title=title,
                body=body,
                data=payload_data,
                db=db,
            )
        )

    return doc


async def broadcast_notification(
    db: AsyncIOMotorDatabase,
    target_roles: List[str],
    title: str,
    body: str,
    notification_type: str,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
):
    """Broadcast notification to all active users with specified roles without blocking HTTP response."""
    query: dict = {"account_status": "active"}
    if "all" not in target_roles:
        query["role"] = {"$in": target_roles}

    users = await db.users.find(query, {"_id": 1}).to_list(length=500)
    if not users:
        return

    now = datetime.now(timezone.utc)
    user_ids = [str(u["_id"]) for u in users]
    docs = [
        {
            "user_id": uid,
            "title": title,
            "body": body,
            "notification_type": notification_type,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "is_read": False,
            "created_at": now,
        }
        for uid in user_ids
    ]

    insert_many_fn = getattr(db.notifications, "insert_many", None)
    if callable(insert_many_fn):
        res = await insert_many_fn(docs)
        inserted_ids = [str(_id) for _id in getattr(res, "inserted_ids", [])]
    else:
        inserted_ids = []
        for d in docs:
            res = await db.notifications.insert_one(d)
            inserted_ids.append(str(res.inserted_id))

    tokens_map = await _lookup_tokens_for_users(db, user_ids)
    all_messages: List[dict] = []
    for idx, uid in enumerate(user_ids):
        toks = tokens_map.get(uid, [])
        if not toks:
            continue
        notif_id = inserted_ids[idx] if idx < len(inserted_ids) else None
        payload_data = _build_push_data(notif_id, notification_type, entity_type, entity_id)
        for t in toks:
            if t and (t.startswith("ExponentPushToken") or t.startswith("ExpoPushToken")):
                all_messages.append({
                    "to": t,
                    "sound": "default",
                    "title": title,
                    "body": body,
                    "channelId": "default",
                    "priority": "high",
                    "_displayInForeground": True,
                    "data": payload_data,
                })

    if all_messages:
        _schedule_background_push(_send_expo_messages_chunked(all_messages, db=db))


async def _send_expo_messages_chunked(
    messages: List[dict],
    db: Optional[AsyncIOMotorDatabase] = None,
) -> None:
    """Send Expo push messages in batches of 100 and prune unregistered dead tokens."""
    if not messages:
        return
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            for i in range(0, len(messages), 100):
                chunk = messages[i:i + 100]
                resp = await client.post(EXPO_PUSH_URL, json=chunk)
                if resp.status_code != 200:
                    logger.warning(f"Expo push API returned status {resp.status_code}: {resp.text}")
                    continue

                body_json = resp.json() if resp.content else {}
                tickets = body_json.get("data") if isinstance(body_json, dict) else None
                if db is not None and isinstance(tickets, list):
                    dead_tokens: List[str] = []
                    for msg, ticket in zip(chunk, tickets):
                        if (
                            isinstance(ticket, dict)
                            and ticket.get("status") == "error"
                            and isinstance(ticket.get("details"), dict)
                            and ticket["details"].get("error") == "DeviceNotRegistered"
                        ):
                            dead_tokens.append(msg["to"])
                    if dead_tokens:
                        delete_many_fn = getattr(db.push_tokens, "delete_many", None)
                        if callable(delete_many_fn):
                            await delete_many_fn({"token": {"$in": dead_tokens}})
                        else:
                            for dt in dead_tokens:
                                await db.push_tokens.delete_one({"token": dt})
                        logger.info(f"Pruned {len(dead_tokens)} unregistered Expo push token(s).")
    except Exception as e:
        logger.warning(f"Push notification delivery skipped: {e}")


async def send_expo_push_notifications(
    tokens: List[str],
    title: str,
    body: str,
    data: Optional[dict] = None,
    db: Optional[AsyncIOMotorDatabase] = None,
):
    """
    Deliver real push notifications via Expo Push API.
    Configured with high priority, default sound, and 'default' channel for Android Heads-Up display.
    """
    messages = [
        {
            "to": t,
            "sound": "default",
            "title": title,
            "body": body,
            "channelId": "default",
            "priority": "high",
            "_displayInForeground": True,
            "data": data or {},
        }
        for t in tokens
        if t and (t.startswith("ExponentPushToken") or t.startswith("ExpoPushToken"))
    ]
    await _send_expo_messages_chunked(messages, db=db)
