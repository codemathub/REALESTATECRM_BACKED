from datetime import datetime, timedelta, timezone
from typing import Optional
from bson import ObjectId
from fastapi import HTTPException, status


async def check_assignee_time_conflict(
    db,
    assignee_id: Optional[str],
    scheduled_utc: datetime,
    exclude_visit_id: Optional[str] = None,
    exclude_meeting_id: Optional[str] = None,
) -> None:
    """Block scheduling or rescheduling a visit/meeting if the same executive already has an active visit/meeting within ±29 minutes."""
    if not assignee_id:
        return
    uid = str(assignee_id).strip()
    if not uid:
        return

    window_start = scheduled_utc - timedelta(minutes=29)
    window_end = scheduled_utc + timedelta(minutes=29)

    visit_query: dict = {
        "assigned_to": uid,
        "status": {"$in": ["scheduled", "confirmed", "rescheduled", "claimed"]},
        "scheduled_at": {"$gte": window_start, "$lte": window_end},
    }
    if exclude_visit_id:
        visit_query["visit_id"] = {"$ne": exclude_visit_id}

    conflict_visit = await db.visits.find_one(visit_query)
    if conflict_visit:
        u_doc = await db.users.find_one({"_id": ObjectId(uid)}) if ObjectId.is_valid(uid) else None
        uname = (u_doc or {}).get("full_name") or "This executive"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Time slot locked: {uname} already has Visit {conflict_visit.get('visit_id')} scheduled around that time. Please choose another time or another executive.",
        )

    meeting_query: dict = {
        "responsible_user_id": uid,
        "status": {"$in": ["scheduled", "rescheduled"]},
        "scheduled_at": {"$gte": window_start, "$lte": window_end},
    }
    if exclude_meeting_id:
        meeting_query["id"] = {"$ne": exclude_meeting_id}

    conflict_meeting = await db.meetings.find_one(meeting_query)
    if conflict_meeting:
        u_doc = await db.users.find_one({"_id": ObjectId(uid)}) if ObjectId.is_valid(uid) else None
        uname = (u_doc or {}).get("full_name") or "This executive"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Time slot locked: {uname} already has Meeting {conflict_meeting.get('id')} scheduled around that time. Please choose another time or another executive.",
        )
