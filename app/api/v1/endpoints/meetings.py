from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.app.api.v1.endpoints.enquiries import get_enquiry_doc
from backend.app.api.v1.endpoints.properties import get_property_doc
from backend.app.core.database import get_database
from backend.app.core.datetime_utils import ensure_utc
from backend.app.core.deps import get_current_user, require_roles
from backend.app.schemas.meeting import (
    MeetingAssignRequest,
    MeetingCompleteRequest,
    MeetingCreate,
    MeetingFieldNotifyRequest,
    MeetingListResponse,
    MeetingRescheduleRequest,
    MeetingResponse,
)
from backend.app.services.notification_service import create_in_app_notification
from backend.app.services.property_service import log_activity
from backend.app.services.sequence_service import generate_meeting_id
from backend.app.services.schedule_guard import check_assignee_time_conflict

router = APIRouter()


def _serialize_meeting(doc: Dict[str, Any]) -> MeetingResponse:
    return MeetingResponse(
        id=doc["id"],
        enquiry_id=doc["enquiry_id"],
        customer_id=doc.get("customer_id"),
        customer_name=doc.get("customer_name"),
        customer_phone=doc.get("customer_phone"),
        property_id=doc["property_id"],
        property_label=doc.get("property_label"),
        visit_id=doc.get("visit_id"),
        scheduled_at=ensure_utc(doc["scheduled_at"]),
        location=doc.get("location"),
        notes=doc.get("notes"),
        status=doc.get("status", "scheduled"),
        outcome_reason=doc.get("outcome_reason"),
        token_amount=doc.get("token_amount"),
        token_notes=doc.get("token_notes"),
        reschedule_reason=doc.get("reschedule_reason"),
        rescheduled_count=doc.get("rescheduled_count", 0),
        scheduled_by_id=doc["scheduled_by_id"],
        scheduled_by_name=doc["scheduled_by_name"],
        responsible_user_id=doc.get("responsible_user_id") or doc.get("scheduled_by_id"),
        responsible_user_name=doc.get("responsible_user_name") or doc.get("scheduled_by_name"),
        completed_by_id=doc.get("completed_by_id"),
        completed_by_name=doc.get("completed_by_name"),
        completed_at=ensure_utc(doc["completed_at"]) if doc.get("completed_at") else None,
        field_notes=doc.get("field_notes"),
        field_notified_by_id=doc.get("field_notified_by_id"),
        field_notified_by_name=doc.get("field_notified_by_name"),
        field_notified_at=ensure_utc(doc["field_notified_at"]) if doc.get("field_notified_at") else None,
        created_at=ensure_utc(doc["created_at"]),
        updated_at=ensure_utc(doc["updated_at"]),
    )


async def _get_meeting_doc(db, meeting_id: str) -> Optional[Dict[str, Any]]:
    clean_id = (meeting_id or "").strip()
    doc = await db.meetings.find_one({"id": clean_id})
    if not doc and clean_id.upper() != clean_id:
        doc = await db.meetings.find_one({"id": clean_id.upper()})
    if not doc:
        doc = await db.meetings.find_one({"meeting_id": clean_id.upper()})
    if not doc and ObjectId.is_valid(clean_id):
        doc = await db.meetings.find_one({"_id": ObjectId(clean_id)})
    return doc


@router.get("", response_model=MeetingListResponse)
async def list_meetings(
    enquiry_id: Optional[str] = Query(None),
    property_id: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    role = current_user.get("role")
    db = get_database()

    query: Dict[str, Any] = {}
    if enquiry_id:
        query["enquiry_id"] = enquiry_id
    if property_id:
        query["property_id"] = property_id.upper()
    if status_filter:
        query["status"] = status_filter
    if role == "executive":
        query["$or"] = [
            {"scheduled_by_id": str(current_user["_id"])},
            {"responsible_user_id": str(current_user["_id"])},
        ]
    elif role == "field_executive":
        query["responsible_user_id"] = str(current_user["_id"])

    docs = await db.meetings.find(query).sort("scheduled_at", -1).to_list(length=500)
    return MeetingListResponse(items=[_serialize_meeting(d) for d in docs], total=len(docs))


@router.post("", response_model=MeetingResponse, status_code=status.HTTP_201_CREATED)
async def schedule_meeting(
    payload: MeetingCreate,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    db = get_database()
    enquiry = await get_enquiry_doc(db, payload.enquiry_id.strip().upper())
    if not enquiry:
        raise HTTPException(status_code=404, detail=f"Enquiry '{payload.enquiry_id}' not found")

    raw_prop_id = (payload.property_id or "").strip().upper()
    is_outside_prop = raw_prop_id in ("OTHER", "OUTSIDE", "EXTERNAL")
    prop = None if is_outside_prop else await get_property_doc(db, raw_prop_id)
    if not is_outside_prop and not prop:
        raise HTTPException(status_code=404, detail=f"Property '{payload.property_id}' not found")

    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    if actor_role == "executive":
        owner_id = enquiry.get("claimed_by") or enquiry.get("assigned_to")
        if owner_id and owner_id != actor_id:
            raise HTTPException(status_code=403, detail="This enquiry is assigned to another Executive.")

    enq_id = enquiry["enquiry_id"]
    prop_id = "OTHER" if is_outside_prop else prop["property_id"]

    # Guard: Block meeting scheduling if a Deal is already in Closing or Closed (or property is rented/sold/reserved/unavailable) or a successful meeting exists
    if (not is_outside_prop and prop.get("status") in ("rented", "sold", "reserved", "archived", "unavailable")) or enquiry.get("status") in ("deal_closed", "closing", "closing_initiated", "fulfilled", "aborted"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A deal is already in Closing or Closed for this enquiry/property. Scheduling is locked unless the deal is aborted.",
        )
    enq_deal_or_win = await db.deals.find_one({"enquiry_id": enq_id, "deal_stage": {"$in": ["closing", "closed"]}}) or await db.meetings.find_one({"enquiry_id": enq_id, "status": "deal_closed"})
    if enq_deal_or_win:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This enquiry already has a successful meeting or closing deal. Scheduling is locked unless aborted.",
        )
    if not is_outside_prop:
        prop_deal_or_win = await db.deals.find_one({"property_id": prop_id, "deal_stage": {"$in": ["closing", "closed"]}}) or await db.meetings.find_one({"property_id": prop_id, "status": "deal_closed"})
        if prop_deal_or_win:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This property already has a successful meeting or closing deal. Scheduling is locked unless aborted.",
            )

    # Guard 4: Cannot schedule a meeting if an active/incomplete Visit exists for this lead
    incomplete_visit = await db.visits.find_one({
        "enquiry_id": enq_id,
        "status": {"$in": ["scheduled", "confirmed", "rescheduled", "claimed"]},
    })
    if incomplete_visit:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot schedule a meeting while a visit is still active for this customer. Please complete or cancel the visit first.",
        )

    # Duplicate Meeting Guard: cannot schedule >1 active meeting for the same property and enquiry
    active_statuses = ["scheduled", "rescheduled"]
    dup_filter: Dict[str, Any] = {
        "property_id": prop_id,
        "enquiry_id": enq_id,
        "status": {"$in": active_statuses},
    }

    existing = await db.meetings.find_one(dup_filter)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active meeting is already scheduled for this customer and property.",
        )

    now = datetime.now(timezone.utc)
    sched_utc = ensure_utc(payload.scheduled_at)
    if sched_utc < now - timedelta(minutes=2):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot schedule a meeting for a past date or time. Please choose a future date and time.",
        )
    resp_uid = payload.responsible_user_id or str(current_user["_id"])
    await check_assignee_time_conflict(db, resp_uid, sched_utc)
    meeting_id = await generate_meeting_id(db)
    prop_label = (
        payload.location or "Outside / Broker Property"
        if is_outside_prop
        else (prop.get("display_prop_id") or f"{prop.get('society_name', '')} {prop.get('unit_number', '')}".strip() or prop_id)
    )

    doc = {
        "id": meeting_id,
        "enquiry_id": enq_id,
        "customer_id": enquiry.get("customer_id"),
        "customer_name": enquiry.get("customer_name"),
        "customer_phone": enquiry.get("customer_phone"),
        "property_id": prop_id,
        "property_label": prop_label,
        "visit_id": payload.visit_id,
        "scheduled_at": ensure_utc(payload.scheduled_at),
        "location": payload.location or (None if is_outside_prop else prop.get("society_name")),
        "notes": payload.notes,
        "status": "scheduled",
        "outcome_reason": None,
        "reschedule_reason": None,
        "rescheduled_count": 0,
        "scheduled_by_id": actor_id,
        "scheduled_by_name": actor_name,
        "responsible_user_id": payload.responsible_user_id or actor_id,
        "responsible_user_name": payload.responsible_user_name or actor_name,
        "completed_by_id": None,
        "completed_by_name": None,
        "completed_at": None,
        "created_at": now,
        "updated_at": now,
    }
    await db.meetings.insert_one(doc)

    await db.enquiries.update_one(
        {"enquiry_id": enq_id},
        {"$set": {"status": "meeting_scheduled", "updated_at": now}},
    )

    notify_targets = set()
    exec_owner = enquiry.get("claimed_by") or enquiry.get("assigned_to") or actor_id
    if exec_owner:
        notify_targets.add(str(exec_owner))
    if doc.get("responsible_user_id"):
        notify_targets.add(str(doc["responsible_user_id"]))
    for target_uid in notify_targets:
        await create_in_app_notification(
            db=db,
            user_id=target_uid,
            title=f"Meeting {meeting_id} Scheduled",
            body=f"Meeting scheduled for {doc.get('customer_name') or enq_id} on {prop_label}.",
            notification_type="meeting_scheduled",
            entity_type="enquiry",
            entity_id=enq_id,
        )

    msg = f"Meeting {meeting_id} scheduled for {doc.get('customer_name') or enq_id} on property {prop_label}"
    await log_activity(
        db=db,
        event_type="meeting.scheduled",
        entity_type="meeting",
        entity_id=meeting_id,
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "enquiry_id": enq_id, "property_id": prop_id, "scheduled_at": doc["scheduled_at"].isoformat(), "message": msg},
    )
    await log_activity(
        db=db,
        event_type="meeting.scheduled",
        entity_type="enquiry",
        entity_id=enq_id,
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "property_id": prop_id, "scheduled_at": doc["scheduled_at"].isoformat(), "message": msg},
    )
    await log_activity(
        db=db,
        event_type="meeting.scheduled",
        entity_type="property",
        entity_id=prop_id,
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "enquiry_id": enq_id, "customer_name": doc.get("customer_name"), "message": msg},
    )

    return _serialize_meeting(doc)


@router.post("/{meeting_id}/reschedule", response_model=MeetingResponse)
async def reschedule_meeting(
    meeting_id: str,
    payload: MeetingRescheduleRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    db = get_database()
    meeting = await _get_meeting_doc(db, meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    canonical_id = meeting["id"]
    if meeting.get("status") in ("deal_closed", "meeting_fail", "cancelled"):
        _st = meeting.get("status")
        _msg = (
            "This meeting has already been marked successful."
            if _st == "deal_closed"
            else "This meeting has already been marked unsuccessful."
            if _st == "meeting_fail"
            else "This meeting has already been cancelled."
        )
        raise HTTPException(status_code=400, detail=_msg)

    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    if actor_role == "field_executive":
        raise HTTPException(
            status_code=403,
            detail="Field Executives cannot change assigned meetings. Please inform the assigned Executive and add your notes.",
        )
    if actor_role == "executive" and meeting.get("scheduled_by_id") != actor_id and meeting.get("responsible_user_id") != actor_id:
        enq = await get_enquiry_doc(db, meeting["enquiry_id"])
        owner_id = (enq or {}).get("claimed_by") or (enq or {}).get("assigned_to")
        if owner_id != actor_id:
            raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can reschedule this meeting.")

    now = datetime.now(timezone.utc)
    new_sched_utc = ensure_utc(payload.scheduled_at)
    if new_sched_utc < now - timedelta(minutes=2):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot reschedule a meeting to a past date or time.",
        )
    await check_assignee_time_conflict(db, meeting.get("responsible_user_id"), new_sched_utc, exclude_meeting_id=canonical_id)
    new_count = int(meeting.get("rescheduled_count", 0)) + 1
    await db.meetings.update_one(
        {"id": canonical_id},
        {
            "$set": {
                "scheduled_at": ensure_utc(payload.scheduled_at),
                "reschedule_reason": payload.reason.strip(),
                "status": "rescheduled",
                "rescheduled_count": new_count,
                "updated_at": now,
            }
        },
    )
    updated = await db.meetings.find_one({"id": canonical_id})

    # Final Patch Rule 3: Notify Executive when Field Executive reschedules an assigned meeting
    if actor_role == "field_executive" and meeting.get("scheduled_by_id") and str(meeting.get("scheduled_by_id")) != actor_id:
        await create_in_app_notification(
            db=db,
            user_id=str(meeting["scheduled_by_id"]),
            title=f"Meeting {canonical_id} Rescheduled by {actor_name}",
            body=f"Reason: {payload.reason.strip()}",
            notification_type="meeting_rescheduled",
            entity_type="enquiry",
            entity_id=meeting["enquiry_id"],
        )

    msg = f"Meeting {canonical_id} rescheduled: {payload.reason.strip()}"
    await log_activity(
        db=db,
        event_type="meeting.rescheduled",
        entity_type="meeting",
        entity_id=canonical_id,
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": canonical_id, "enquiry_id": meeting["enquiry_id"], "reason": payload.reason.strip(), "message": msg},
    )
    await log_activity(
        db=db,
        event_type="meeting.rescheduled",
        entity_type="enquiry",
        entity_id=meeting["enquiry_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "reason": payload.reason.strip(), "message": msg},
    )
    await log_activity(
        db=db,
        event_type="meeting.rescheduled",
        entity_type="property",
        entity_id=meeting["property_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "enquiry_id": meeting["enquiry_id"], "reason": payload.reason.strip(), "message": msg},
    )
    return _serialize_meeting(updated)


@router.post("/{meeting_id}/complete", response_model=MeetingResponse)
async def complete_meeting(
    meeting_id: str,
    payload: MeetingCompleteRequest,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    db = get_database()
    meeting = await _get_meeting_doc(db, meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    canonical_id = meeting["id"]
    if meeting.get("status") in ("deal_closed", "meeting_fail", "cancelled"):
        _st = meeting.get("status")
        _msg = (
            "This meeting has already been marked successful."
            if _st == "deal_closed"
            else "This meeting has already been marked unsuccessful."
            if _st == "meeting_fail"
            else "This meeting has already been cancelled."
        )
        raise HTTPException(status_code=400, detail=_msg)

    sched_dt = ensure_utc(meeting.get("scheduled_at"))
    now_dt = datetime.now(timezone.utc)
    if sched_dt and sched_dt > now_dt:
        raise HTTPException(
            status_code=400,
            detail="You can mark this meeting as completed only after its scheduled time.",
        )

    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    if actor_role == "field_executive":
        raise HTTPException(
            status_code=403,
            detail="Field Executives cannot change assigned meetings. Please inform the assigned Executive and add your notes.",
        )
    if actor_role == "executive" and meeting.get("scheduled_by_id") != actor_id and meeting.get("responsible_user_id") != actor_id:
        enq = await get_enquiry_doc(db, meeting["enquiry_id"])
        owner_id = (enq or {}).get("claimed_by") or (enq or {}).get("assigned_to")
        if owner_id != actor_id:
            raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can complete this meeting.")

    if payload.outcome == "meeting_fail" and not (payload.reason and payload.reason.strip()):
        raise HTTPException(status_code=400, detail="Please enter a reason before marking this meeting as unsuccessful.")
    if payload.outcome in ("meeting_followup", "deal_closed") and not (payload.notes and len(payload.notes.strip()) >= 3):
        raise HTTPException(status_code=400, detail="Please add meeting notes before completing this action (at least 3 characters).")
    if payload.outcome == "deal_closed" and payload.token_amount is None and not (payload.token_notes and payload.token_notes.strip()):
        raise HTTPException(status_code=400, detail="Please enter the token amount or token details before marking this meeting as successful.")

    now = datetime.now(timezone.utc)
    sched_at = ensure_utc(meeting.get("scheduled_at")) if meeting.get("scheduled_at") else None
    if sched_at and now < sched_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can mark this meeting as completed only after its scheduled time.",
        )

    updated = await db.meetings.find_one_and_update(
        {"id": canonical_id, "status": {"$nin": ["deal_closed", "meeting_fail", "cancelled"]}},
        {
            "$set": {
                "status": payload.outcome,
                "outcome_reason": payload.reason.strip() if payload.reason else None,
                "notes": payload.notes.strip() if payload.notes else meeting.get("notes"),
                "token_amount": payload.token_amount,
                "token_notes": payload.token_notes.strip() if payload.token_notes else None,
                "completed_by_id": None if payload.outcome == "meeting_followup" else actor_id,
                "completed_by_name": None if payload.outcome == "meeting_followup" else actor_name,
                "completed_at": None if payload.outcome == "meeting_followup" else now,
                "updated_at": now,
            }
        },
        return_document=True,
    )
    if not updated:
        raise HTTPException(status_code=409, detail="Meeting state already transitioned (concurrent action blocked)")

    # Recompute enquiry active meeting status + handle customer_id removal on meeting_fail
    enq_id = meeting["enquiry_id"]
    active_m_cnt = await db.meetings.count_documents({
        "enquiry_id": enq_id,
        "status": {"$in": ["scheduled", "rescheduled", "meeting_followup"]},
    })
    enq_updates: Dict[str, Any] = {
        "has_active_meeting": active_m_cnt > 0,
        "active_meeting_count": active_m_cnt,
        "updated_at": now,
    }
    if payload.outcome == "deal_closed":
        enq_updates["status"] = "closing_initiated"
    if payload.outcome == "meeting_fail":
        old_cust_id = meeting.get("customer_id")
        enq_updates["customer_id"] = None
        await db.meetings.update_one({"id": canonical_id}, {"$set": {"customer_id": None}})
        if active_m_cnt == 0:
            enq_updates["status"] = "follow_up"
        if old_cust_id:
            await log_activity(
                db=db,
                event_type="customer_id.removed",
                entity_type="enquiry",
                entity_id=enq_id,
                actor_id=actor_id,
                actor_name=actor_name,
                actor_role=actor_role,
                details={"removed_customer_id": old_cust_id, "reason": "Meeting marked Failed", "message": f"Customer ID {old_cust_id} removed after meeting {canonical_id} failed"},
            )
    await db.enquiries.update_one({"enquiry_id": enq_id}, {"$set": enq_updates})

    # Addendum Rule 4: If Admin/another agent marks meeting successful, notify handling Executive to move to Closing Deal
    if payload.outcome == "deal_closed":
        enq_doc = await get_enquiry_doc(db, meeting["enquiry_id"])
        exec_owner = (enq_doc or {}).get("claimed_by") or (enq_doc or {}).get("assigned_to") or meeting.get("scheduled_by_id")
        if exec_owner and str(exec_owner) != actor_id:
            await create_in_app_notification(
                db=db,
                user_id=str(exec_owner),
                title=f"Meeting {canonical_id} Successful — Ready for Closing Deal",
                body=f"{actor_name} logged meeting success & token for {meeting.get('customer_name') or meeting['enquiry_id']}. Move to Closing Deal.",
                notification_type="meeting_success",
                entity_type="enquiry",
                entity_id=meeting["enquiry_id"],
            )

    event_type = (
        "meeting.deal_closed"
        if payload.outcome == "deal_closed"
        else ("meeting.followup" if payload.outcome == "meeting_followup" else "meeting.failed")
    )
    msg = (
        f"Meeting {canonical_id} marked Successful (Token logged)"
        if payload.outcome == "deal_closed"
        else (
            f"Meeting {canonical_id} in Follow-up: {payload.notes}"
            if payload.outcome == "meeting_followup"
            else f"Meeting {canonical_id} marked Failed: {payload.reason}"
        )
    )
    await log_activity(
        db=db,
        event_type=event_type,
        entity_type="meeting",
        entity_id=canonical_id,
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": canonical_id, "enquiry_id": meeting["enquiry_id"], "outcome": payload.outcome, "reason": payload.reason, "notes": payload.notes, "token_amount": payload.token_amount, "message": msg},
    )
    await log_activity(
        db=db,
        event_type=event_type,
        entity_type="enquiry",
        entity_id=meeting["enquiry_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "outcome": payload.outcome, "reason": payload.reason, "message": msg},
    )
    await log_activity(
        db=db,
        event_type=event_type,
        entity_type="property",
        entity_id=meeting["property_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "enquiry_id": meeting["enquiry_id"], "outcome": payload.outcome, "reason": payload.reason, "message": msg},
    )
    return _serialize_meeting(updated)


@router.post("/{meeting_id}/assign", response_model=MeetingResponse)
async def assign_meeting(
    meeting_id: str,
    payload: MeetingAssignRequest,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    """Assign or reassign a scheduled meeting to an eligible active user (Self, Executive, Field Executive, or Admin)."""
    db = get_database()
    meeting = await _get_meeting_doc(db, meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    canonical_id = meeting["id"]

    if meeting.get("status") in ("deal_closed", "meeting_fail", "cancelled"):
        raise HTTPException(status_code=400, detail="Completed or cancelled meetings cannot be reassigned.")

    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = (current_user.get("role") or "executive").lower()

    if actor_role == "executive":
        enq = await get_enquiry_doc(db, meeting["enquiry_id"])
        owner_id = (enq or {}).get("claimed_by") or (enq or {}).get("assigned_to")
        if meeting.get("scheduled_by_id") != actor_id and meeting.get("responsible_user_id") != actor_id and owner_id != actor_id:
            raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can assign this meeting.")

    target_uid = payload.responsible_user_id.strip()
    target_user = await db.users.find_one({"_id": ObjectId(target_uid)}) if ObjectId.is_valid(target_uid) else None
    if not target_user:
        raise HTTPException(status_code=404, detail="Selected user was not found.")
    if str(target_user.get("account_status", "active")).lower() != "active":
        raise HTTPException(status_code=400, detail="Cannot assign a meeting to an inactive user.")
    target_role = str(target_user.get("role") or "").lower()
    allowed_target_roles = (
        ["executive", "field_executive", "admin"]
        if actor_role == "executive"
        else ["super_admin", "admin", "executive", "field_executive"]
    )
    if target_role not in allowed_target_roles:
        raise HTTPException(status_code=403, detail="You do not have permission to assign this meeting to the selected role.")

    sched_utc = ensure_utc(meeting.get("scheduled_at")) if meeting.get("scheduled_at") else None
    if sched_utc:
        await check_assignee_time_conflict(db, str(target_user["_id"]), sched_utc, exclude_meeting_id=canonical_id)

    prev_uid = str(meeting.get("responsible_user_id") or "")
    prev_name = meeting.get("responsible_user_name") or "Unassigned"
    new_uid = str(target_user["_id"])
    new_name = target_user.get("full_name") or target_user.get("email") or "Staff"
    now = datetime.now(timezone.utc)

    update_set: Dict[str, Any] = {
        "responsible_user_id": new_uid,
        "responsible_user_name": new_name,
        "assigned_by_id": actor_id,
        "assigned_by_name": actor_name,
        "assigned_at": now,
        "updated_at": now,
    }
    if payload.notes and payload.notes.strip():
        update_set["notes"] = payload.notes.strip()

    updated = await db.meetings.find_one_and_update(
        {"id": canonical_id},
        {"$set": update_set},
        return_document=True,
    )

    if prev_uid and prev_uid != new_uid:
        await db.notifications.update_many(
            {
                "user_id": prev_uid,
                "entity_type": "enquiry",
                "entity_id": meeting["enquiry_id"],
                "notification_type": {"$in": ["meeting_scheduled", "meeting_assigned"]},
                "is_read": False,
            },
            {"$set": {"is_read": True, "read_at": now}},
        )

    await create_in_app_notification(
        db=db,
        user_id=new_uid,
        title=f"Meeting {canonical_id} Assigned to You",
        body=f"{actor_name} assigned Meeting {canonical_id} ({meeting.get('customer_name') or meeting['enquiry_id']}) to you.",
        notification_type="meeting_assigned",
        entity_type="enquiry",
        entity_id=meeting["enquiry_id"],
    )

    msg = f"Meeting {canonical_id} assigned from {prev_name} to {new_name} by {actor_name}"
    if payload.notes and payload.notes.strip():
        msg += f" — Instructions: {payload.notes.strip()}"
    for ent_type, ent_id in [("meeting", canonical_id), ("enquiry", meeting["enquiry_id"]), ("property", meeting.get("property_id"))]:
        if ent_id:
            await log_activity(
                db=db,
                event_type="meeting.assigned",
                entity_type=ent_type,
                entity_id=ent_id,
                actor_id=actor_id,
                actor_name=actor_name,
                actor_role=actor_role,
                details={
                    "meeting_id": canonical_id,
                    "enquiry_id": meeting["enquiry_id"],
                    "from": prev_name,
                    "to": new_name,
                    "assigned_to_name": new_name,
                    "notes": payload.notes.strip() if payload.notes else None,
                    "message": msg,
                },
            )
    return _serialize_meeting(updated)


@router.post("/{meeting_id}/notify-executive", response_model=MeetingResponse)
async def notify_executive_from_meeting(
    meeting_id: str,
    payload: MeetingFieldNotifyRequest,
    current_user: Dict[str, Any] = Depends(require_roles(["field_executive"])),
):
    """Allow an assigned Field Executive to send meeting notes to the handling Executive so they can complete the meeting and start documentation."""
    db = get_database()
    meeting = await _get_meeting_doc(db, meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    canonical_id = meeting["id"]
    if meeting.get("status") in ("deal_closed", "meeting_fail", "cancelled"):
        _st = meeting.get("status")
        _msg = (
            "This meeting has already been marked successful."
            if _st == "deal_closed"
            else "This meeting has already been marked unsuccessful."
            if _st == "meeting_fail"
            else "This meeting has already been cancelled."
        )
        raise HTTPException(status_code=400, detail=_msg)

    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "Field Executive"
    actor_role = current_user.get("role", "field_executive")

    if str(meeting.get("responsible_user_id") or "") != actor_id:
        raise HTTPException(status_code=403, detail="You can only send notes for meetings assigned to you.")

    clean_notes = payload.notes.strip()
    if len(clean_notes) < 3:
        raise HTTPException(status_code=400, detail="Please add meeting notes before notifying the Executive (at least 3 characters).")

    now = datetime.now(timezone.utc)
    updated = await db.meetings.find_one_and_update(
        {"id": canonical_id},
        {
            "$set": {
                "field_notes": clean_notes,
                "field_notified_by_id": actor_id,
                "field_notified_by_name": actor_name,
                "field_notified_at": now,
                "updated_at": now,
            }
        },
        return_document=True,
    )

    enq_doc = await get_enquiry_doc(db, meeting["enquiry_id"])
    notify_targets = set()
    exec_owner = (enq_doc or {}).get("claimed_by") or (enq_doc or {}).get("assigned_to")
    if exec_owner and str(exec_owner) != actor_id:
        notify_targets.add(str(exec_owner))
    if meeting.get("scheduled_by_id") and str(meeting.get("scheduled_by_id")) != actor_id:
        notify_targets.add(str(meeting["scheduled_by_id"]))

    for target_uid in notify_targets:
        await create_in_app_notification(
            db=db,
            user_id=target_uid,
            title=f"Meeting {canonical_id}: Ready to Complete & Start Documentation",
            body=f"{actor_name} sent notes for {meeting.get('customer_name') or meeting['enquiry_id']}: {clean_notes}. Complete the meeting and start documentation.",
            notification_type="meeting_ready_to_complete",
            entity_type="enquiry",
            entity_id=meeting["enquiry_id"],
        )

    msg = f"Field Executive {actor_name} notified Executive to complete Meeting {canonical_id}: {clean_notes}"
    await log_activity(
        db=db,
        event_type="meeting.field_notified",
        entity_type="meeting",
        entity_id=canonical_id,
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": canonical_id, "enquiry_id": meeting["enquiry_id"], "notes": clean_notes, "message": msg},
    )
    await log_activity(
        db=db,
        event_type="meeting.field_notified",
        entity_type="enquiry",
        entity_id=meeting["enquiry_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": canonical_id, "notes": clean_notes, "message": msg},
    )
    await log_activity(
        db=db,
        event_type="meeting.field_notified",
        entity_type="property",
        entity_id=meeting["property_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": canonical_id, "enquiry_id": meeting["enquiry_id"], "notes": clean_notes, "message": msg},
    )
    return _serialize_meeting(updated)


async def _assert_meeting_access(db, meeting: Dict[str, Any], current_user: Dict[str, Any], action: str = "view") -> None:
    actor_id = str(current_user["_id"])
    actor_role = (current_user.get("role") or "executive").lower()
    if actor_role in ("super_admin", "admin"):
        return
    if actor_role == "field_executive":
        if action != "view" or str(meeting.get("responsible_user_id") or "") != actor_id:
            raise HTTPException(
                status_code=403,
                detail="Field Executives can only view meetings assigned to them.",
            )
        return
    # executive: only allowed if scheduled by, responsible for, or owns the linked enquiry
    if str(meeting.get("scheduled_by_id") or "") == actor_id or str(meeting.get("responsible_user_id") or "") == actor_id:
        return
    enq = await get_enquiry_doc(db, meeting["enquiry_id"]) if meeting.get("enquiry_id") else None
    owner_id = (enq or {}).get("claimed_by") or (enq or {}).get("assigned_to") or (enq or {}).get("responsible_employee_id")
    if owner_id and str(owner_id) == actor_id:
        return
    raise HTTPException(
        status_code=403,
        detail="Only the executive handling this enquiry/meeting or Admin can access or modify it.",
    )


@router.get("/{meeting_id}/timeline", summary="Meeting activity timeline with actor names")
async def get_meeting_timeline(
    meeting_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    db = get_database()
    meeting = await _get_meeting_doc(db, meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    await _assert_meeting_access(db, meeting, current_user, action="view")
    canonical_id = meeting["id"]
    logs = await db.activity_events.find({
        "$or": [
            {"entity_type": "meeting", "entity_id": canonical_id},
            {"details.meeting_id": canonical_id},
        ]
    }).sort("created_at", -1).to_list(length=200)
    return {
        "meeting_id": canonical_id,
        "items": [
            {
                "event_type": l.get("event_type"),
                "actor_name": l.get("actor_name") or "Staff",
                "actor_role": l.get("actor_role") or "",
                "message": (l.get("details") or {}).get("message") or l.get("event_type"),
                "details": l.get("details") or {},
                "created_at": ensure_utc(l.get("created_at")),
            }
            for l in logs
        ],
    }


@router.delete("/{meeting_id}", status_code=status.HTTP_200_OK)
async def delete_meeting(
    meeting_id: str,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    meeting = await _get_meeting_doc(db, meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    canonical_id = meeting["id"]

    await db.meetings.delete_one({"id": canonical_id})
    await db.notifications.delete_many({"entity_type": "meeting", "entity_id": canonical_id})
    now = datetime.now(timezone.utc)
    enq_id = meeting["enquiry_id"]
    active_m_cnt = await db.meetings.count_documents({
        "enquiry_id": enq_id,
        "status": {"$in": ["scheduled", "rescheduled", "meeting_followup"]},
    })
    enq_doc = await db.enquiries.find_one({"enquiry_id": enq_id})
    enq_set: Dict[str, Any] = {
        "has_active_meeting": active_m_cnt > 0,
        "active_meeting_count": active_m_cnt,
        "updated_at": now,
    }
    if active_m_cnt == 0 and (enq_doc or {}).get("status") == "meeting_scheduled":
        has_active_visit = await db.visits.count_documents({
            "enquiry_id": enq_id,
            "status": {"$in": ["scheduled", "rescheduled", "in_progress"]},
        })
        enq_set["status"] = "visit_scheduled" if has_active_visit > 0 else "follow_up"
    await db.enquiries.update_one({"enquiry_id": enq_id}, {"$set": enq_set})

    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "admin")
    msg = f"Meeting {canonical_id} deleted by {actor_name}"
    await log_activity(
        db=db,
        event_type="meeting.deleted",
        entity_type="enquiry",
        entity_id=meeting["enquiry_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "property_id": meeting["property_id"], "message": msg},
    )
    await log_activity(
        db=db,
        event_type="meeting.deleted",
        entity_type="property",
        entity_id=meeting["property_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"meeting_id": meeting_id, "enquiry_id": meeting["enquiry_id"], "message": msg},
    )
    return {"message": f"Meeting {meeting_id} deleted", "id": meeting_id}
