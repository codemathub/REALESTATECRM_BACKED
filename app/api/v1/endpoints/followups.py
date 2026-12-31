import re
from datetime import datetime, timezone, timedelta
from typing import List, Optional
from bson import ObjectId
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pymongo import ReturnDocument

from backend.app.core.deps import get_current_user
from backend.app.core.database import get_database
from backend.app.core.datetime_utils import ensure_utc
from backend.app.schemas.followup import (
    FollowUpCreate,
    FollowUpComplete,
    FollowUpReschedule,
    FollowUpCancel,
    FollowUpUpdate,
    FollowUpResponse,
    FollowUpsListResponse,
    CalendarAgendaItem,
)
from backend.app.services.sequence_service import generate_followup_id
from backend.app.services.followup_service import recalculate_enquiry_followup_timestamps
from backend.app.api.v1.endpoints.enquiries import get_enquiry_doc
from backend.app.api.v1.endpoints.properties import get_property_doc

router = APIRouter()


class FollowUpAddNote(BaseModel):
    notes: str = Field(..., min_length=2, max_length=2000)


async def get_followup_doc(db, followup_id: str):
    """Fetch follow-up by sequential followup_id or MongoDB _id."""
    query = {"followup_id": followup_id}
    if ObjectId.is_valid(followup_id):
        query = {"$or": [{"followup_id": followup_id}, {"_id": ObjectId(followup_id)}]}
    return await db.followups.find_one(query)


async def followup_doc_to_response(db, doc: dict) -> FollowUpResponse:
    resp_name = None
    if doc.get("responsible_employee"):
        emp = await db.users.find_one({
            "$or": [
                {"_id": ObjectId(doc["responsible_employee"]) if ObjectId.is_valid(doc["responsible_employee"]) else None},
                {"email": doc["responsible_employee"]},
            ]
        })
        if emp:
            resp_name = emp.get("full_name") or emp.get("email")

    now = datetime.now(timezone.utc)
    curr_status = doc.get("status", "scheduled")
    sched_at = ensure_utc(doc.get("scheduled_at")) or now

    # Dynamic due/overdue indicator if scheduled time is in the past
    if curr_status == "scheduled" and sched_at < now:
        curr_status = "due"

    return FollowUpResponse(
        id=str(doc["_id"]),
        followup_id=doc["followup_id"],
        entity_type=doc.get("entity_type", "enquiry"),
        customer_id=doc.get("customer_id"),
        customer_name=doc.get("customer_name") or doc.get("property_label") or "Record",
        customer_phone=doc.get("customer_phone", ""),
        enquiry_id=doc.get("enquiry_id"),
        enquiry_requirement=doc.get("enquiry_requirement"),
        property_id=doc.get("property_id"),
        property_label=doc.get("property_label"),
        scheduled_at=sched_at,
        responsible_employee=str(doc.get("responsible_employee", "")),
        responsible_name=resp_name,
        notes=doc.get("notes", ""),
        status=curr_status,
        outcome=doc.get("outcome"),
        remarks=doc.get("remarks"),
        completed_at=ensure_utc(doc.get("completed_at")),
        reschedule_reason=doc.get("reschedule_reason"),
        cancellation_reason=doc.get("cancellation_reason"),
        created_by=str(doc.get("created_by", "")),
        created_at=ensure_utc(doc.get("created_at")) or now,
        updated_at=ensure_utc(doc.get("updated_at")) or now,
    )


@router.post("", response_model=FollowUpResponse, status_code=status.HTTP_201_CREATED)
async def create_followup(
    payload: FollowUpCreate,
    current_user: dict = Depends(get_current_user),
):
    """
    PRD Section 5.12: Schedule a follow-up for a customer enquiry.
    Derives authoritative enquiry timestamps.
    """
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot manage follow-ups. Please contact your assigned Executive.")
    if not payload.notes or len(payload.notes.strip()) < 2:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please add follow-up notes (at least 2 characters).")
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    responsible = payload.responsible_employee or user_id_str
    followup_id = await generate_followup_id(db)

    if payload.entity_type == "property":
        if not payload.property_id:
            raise HTTPException(status_code=400, detail="property_id is required for property follow-up.")
        prop = await get_property_doc(db, payload.property_id)
        if not prop:
            raise HTTPException(status_code=404, detail=f"Property '{payload.property_id}' not found.")
        prop_label = prop.get("display_prop_id") or f"{prop.get('society_name', '')} ({prop['property_id']})"
        sched_at = payload.scheduled_at or now
        fu_status = "scheduled" if payload.scheduled_at else "completed"
        doc = {
            "followup_id": followup_id,
            "entity_type": "property",
            "property_id": prop["property_id"],
            "property_label": prop_label,
            "customer_id": None,
            "customer_name": prop.get("owner_name", "Owner"),
            "customer_phone": prop.get("owner_phone", ""),
            "enquiry_id": None,
            "enquiry_requirement": prop.get("property_type"),
            "scheduled_at": sched_at,
            "responsible_employee": responsible,
            "notes": payload.notes,
            "status": fu_status,
            "created_by": user_id_str,
            "created_at": now,
            "updated_at": now,
        }
        prior_scheduled = await db.followups.find(
            {"entity_type": "property", "property_id": prop["property_id"], "status": {"$in": ["scheduled", "due", "missed"]}}
        ).to_list(length=50)
        if prior_scheduled:
            await db.followups.update_many(
                {"entity_type": "property", "property_id": prop["property_id"], "status": {"$in": ["scheduled", "due", "missed"]}},
                {"$set": {"status": "completed", "completed_at": now, "updated_at": now}},
            )
            for p_doc in prior_scheduled:
                p_sched = ensure_utc(p_doc.get("scheduled_at"))
                was_overdue = bool(p_sched and p_sched < now)
                await log_activity(
                    db=db,
                    event_type="followup.overdue_completed" if was_overdue else "followup.reminder_completed",
                    entity_type="property",
                    entity_id=prop["property_id"],
                    actor_id=user_id_str,
                    actor_name=current_user.get("full_name", ""),
                    actor_role=current_user.get("role", "executive"),
                    details={
                        "followup_id": p_doc.get("followup_id"),
                        "due_at": p_sched.isoformat() if p_sched else None,
                        "completed_at": now.isoformat(),
                        "notes": payload.notes,
                        "was_overdue": was_overdue,
                    },
                )
        result = await db.followups.insert_one(doc)
        doc["_id"] = result.inserted_id
        await db.activity_events.insert_one({
            "event_type": "followup.created",
            "entity_type": "property",
            "entity_id": prop["property_id"],
            "actor_id": user_id_str,
            "actor_name": current_user.get("full_name", ""),
            "actor_role": current_user.get("role", "executive"),
            "details": {"followup_id": followup_id, "notes": payload.notes, "scheduled_at": sched_at.isoformat()},
            "created_at": now,
        })
        return await followup_doc_to_response(db, doc)

    if not payload.enquiry_id:
        raise HTTPException(status_code=400, detail="enquiry_id is required for enquiry follow-up.")
    enquiry = await get_enquiry_doc(db, payload.enquiry_id)
    if not enquiry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Enquiry '{payload.enquiry_id}' not found.",
        )

    sched_at = payload.scheduled_at or now
    fu_status = "scheduled" if payload.scheduled_at else "completed"
    doc = {
        "followup_id": followup_id,
        "entity_type": "enquiry",
        "customer_id": enquiry.get("customer_id"),
        "customer_name": enquiry.get("customer_name", "Customer"),
        "customer_phone": enquiry.get("customer_phone", ""),
        "enquiry_id": enquiry["enquiry_id"],
        "enquiry_requirement": enquiry.get("looking_for"),
        "property_id": None,
        "property_label": None,
        "scheduled_at": sched_at,
        "responsible_employee": responsible,
        "notes": payload.notes,
        "status": fu_status,
        "created_by": user_id_str,
        "created_at": now,
        "updated_at": now,
    }

    prior_scheduled = await db.followups.find(
        {"enquiry_id": enquiry["enquiry_id"], "status": {"$in": ["scheduled", "due", "missed"]}}
    ).to_list(length=50)
    if prior_scheduled:
        await db.followups.update_many(
            {"enquiry_id": enquiry["enquiry_id"], "status": {"$in": ["scheduled", "due", "missed"]}},
            {"$set": {"status": "completed", "completed_at": now, "updated_at": now}},
        )
        actor_name_log = current_user.get("full_name") or current_user.get("email") or "Staff"
        for p_doc in prior_scheduled:
            p_sched = ensure_utc(p_doc.get("scheduled_at"))
            was_overdue = bool(p_sched and p_sched < now)
            await log_activity(
                db=db,
                event_type="followup.overdue_completed" if was_overdue else "followup.reminder_completed",
                entity_type="enquiry",
                entity_id=enquiry["enquiry_id"],
                actor_id=user_id_str,
                actor_name=actor_name_log,
                actor_role=current_user.get("role", "executive"),
                details={
                    "followup_id": p_doc.get("followup_id"),
                    "enquiry_id": enquiry["enquiry_id"],
                    "due_at": p_sched.isoformat() if p_sched else None,
                    "completed_at": now.isoformat(),
                    "notes": payload.notes,
                    "was_overdue": was_overdue,
                },
            )
    result = await db.followups.insert_one(doc)
    doc["_id"] = result.inserted_id

    # Recalculate derived enquiry timestamps & move new/contacted enquiry to follow_up
    await recalculate_enquiry_followup_timestamps(db, enquiry["enquiry_id"])
    if str(enquiry.get("status") or "new").lower() in ("new", "contacted"):
        await db.enquiries.update_one(
            {"enquiry_id": enquiry["enquiry_id"]},
            {"$set": {"status": "follow_up", "updated_at": now}},
        )

    # Audit event on enquiry timeline + admin activity log
    actor_name = current_user.get("full_name") or current_user.get("email") or "Staff"
    await db.activity_events.insert_one({
        "event_type": "followup.created",
        "entity_type": "enquiry",
        "entity_id": enquiry["enquiry_id"],
        "actor_id": user_id_str,
        "actor_name": actor_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": followup_id,
            "enquiry_id": enquiry["enquiry_id"],
            "notes": payload.notes,
            "scheduled_at": payload.scheduled_at.isoformat(),
            "message": f"Follow-up {followup_id} scheduled by {actor_name}" + (f": {payload.notes}" if payload.notes else ""),
        },
        "created_at": now,
    })

    return await followup_doc_to_response(db, doc)


@router.get("", response_model=FollowUpsListResponse)
async def list_followups(
    range_filter: Optional[str] = Query(None, alias="range", pattern="^(today|upcoming|overdue|completed|all)$"),
    status_filter: Optional[str] = Query(None, alias="status"),
    enquiry_id: Optional[str] = None,
    property_id: Optional[str] = None,
    entity_type: Optional[str] = Query(None, description="enquiry | property"),
    customer_id: Optional[str] = None,
    employee_id: Optional[str] = None,
    search: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=100),
    skip: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    """
    List follow-ups with range filters (today, upcoming, overdue, completed) and employee scopes.
    """
    db = get_database()
    user_role = (current_user.get("role") or "executive").lower()
    user_id_str = str(current_user["_id"])
    if user_role == "field_executive":
        return FollowUpsListResponse(items=[], total=0, overdue_count=0, today_count=0, upcoming_count=0)

    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    query: dict = {}
    and_clauses: list = []
    if user_role == "executive":
        and_clauses.append({
            "$or": [
                {"responsible_employee": user_id_str},
                {"created_by": user_id_str},
            ]
        })

    if enquiry_id:
        query["enquiry_id"] = enquiry_id
    if property_id:
        query["property_id"] = property_id.upper()
    if entity_type:
        if entity_type == "enquiry":
            and_clauses.append({"$or": [{"entity_type": "enquiry"}, {"entity_type": {"$exists": False}}]})
        else:
            query["entity_type"] = entity_type
    if customer_id:
        query["customer_id"] = customer_id
    if employee_id:
        query["responsible_employee"] = employee_id

    if range_filter == "today":
        query["scheduled_at"] = {"$gte": today_start, "$lt": today_end}
        query["status"] = {"$in": ["scheduled", "due"]}
    elif range_filter == "upcoming":
        query["scheduled_at"] = {"$gte": today_end}
        query["status"] = {"$in": ["scheduled", "due"]}
    elif range_filter == "overdue":
        query["scheduled_at"] = {"$lt": now}
        query["status"] = {"$in": ["scheduled", "due", "missed"]}
    elif range_filter == "completed":
        query["status"] = "completed"

    if status_filter and status_filter.lower() != "all":
        query["status"] = status_filter.lower()

    if search:
        escaped = re.escape(search.strip())
        and_clauses.append({
            "$or": [
                {"followup_id": {"$regex": escaped, "$options": "i"}},
                {"customer_name": {"$regex": escaped, "$options": "i"}},
                {"customer_phone": {"$regex": escaped}},
                {"enquiry_id": {"$regex": escaped, "$options": "i"}},
                {"property_id": {"$regex": escaped, "$options": "i"}},
                {"property_label": {"$regex": escaped, "$options": "i"}},
                {"notes": {"$regex": escaped, "$options": "i"}},
            ]
        })

    if and_clauses:
        query["$and"] = and_clauses

    # Never show pending/overdue reminders for already closed/aborted enquiries
    if range_filter in ("today", "upcoming", "overdue") or (not enquiry_id and range_filter != "completed"):
        closed_enq_docs = await db.enquiries.find(
            {"status": {"$in": ["closing", "closing_initiated", "deal_closed", "fulfilled", "aborted", "not_interested", "cancelled", "lost", "archived"]}},
            {"enquiry_id": 1, "_id": 0},
        ).to_list(length=5000)
        closed_enq_ids = [d["enquiry_id"] for d in closed_enq_docs if d.get("enquiry_id")]
        if closed_enq_ids:
            query.setdefault("$and", []).append({"enquiry_id": {"$nin": closed_enq_ids}})
    else:
        closed_enq_ids = []

    total = await db.followups.count_documents(query)
    docs = await db.followups.find(query).sort("scheduled_at", 1).skip(skip).limit(limit).to_list(length=limit)

    items = [await followup_doc_to_response(db, d) for d in docs]

    # Compute KPI badges (role-scoped)
    kpi_base: dict = {}
    if user_role == "executive":
        kpi_base["$or"] = [
            {"responsible_employee": user_id_str},
            {"created_by": user_id_str},
        ]
    if closed_enq_ids:
        kpi_base["enquiry_id"] = {"$nin": closed_enq_ids}
    overdue_count = await db.followups.count_documents({
        **kpi_base,
        "scheduled_at": {"$lt": now},
        "status": {"$in": ["scheduled", "due", "missed"]},
    })
    today_count = await db.followups.count_documents({
        **kpi_base,
        "scheduled_at": {"$gte": today_start, "$lt": today_end},
        "status": {"$in": ["scheduled", "due"]},
    })
    upcoming_count = await db.followups.count_documents({
        **kpi_base,
        "scheduled_at": {"$gte": today_end},
        "status": {"$in": ["scheduled", "due"]},
    })

    return FollowUpsListResponse(
        items=items,
        total=total,
        overdue_count=overdue_count,
        today_count=today_count,
        upcoming_count=upcoming_count,
    )


@router.get("/calendar/agenda", response_model=List[CalendarAgendaItem])
async def get_calendar_agenda(
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
    current_user: dict = Depends(get_current_user),
):
    """
    PRD Section 5.12: Company calendar agenda grouped by day.
    """
    db = get_database()
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Expected YYYY-MM-DD.")

    docs = await db.followups.find({
        "scheduled_at": {"$gte": start_dt, "$lt": end_dt},
        "status": {"$ne": "cancelled"},
    }).sort("scheduled_at", 1).to_list(length=500)

    # Group by date string
    grouped: dict = {}
    for d in docs:
        item = await followup_doc_to_response(db, d)
        date_key = item.scheduled_at.strftime("%Y-%m-%d")
        if date_key not in grouped:
            grouped[date_key] = []
        grouped[date_key].append(item)

    agenda = [
        CalendarAgendaItem(date=k, total_count=len(v), followups=v)
        for k, v in sorted(grouped.items())
    ]
    return agenda


async def _assert_followup_access(db, doc: dict, current_user: dict) -> None:
    user_role = (current_user.get("role") or "executive").lower()
    if user_role in ("super_admin", "admin"):
        return
    if user_role == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot manage follow-ups. Please contact your assigned Executive.")
    user_id_str = str(current_user["_id"])
    if str(doc.get("responsible_employee") or "") == user_id_str or str(doc.get("created_by") or "") == user_id_str:
        return
    if doc.get("enquiry_id"):
        enq = await db.enquiries.find_one({"enquiry_id": doc["enquiry_id"]})
        if enq and user_id_str in (str(enq.get("claimed_by") or ""), str(enq.get("assigned_to") or ""), str(enq.get("responsible_employee_id") or "")):
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only the executive handling this follow-up or Admin can access or modify it.",
    )


@router.get("/{followup_id}", response_model=FollowUpResponse)
async def get_followup(
    followup_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Retrieve single follow-up."""
    db = get_database()
    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Follow-up '{followup_id}' not found.",
        )
    await _assert_followup_access(db, doc, current_user)
    return await followup_doc_to_response(db, doc)


@router.post("/{followup_id}/complete", response_model=FollowUpResponse)
async def complete_followup(
    followup_id: str,
    payload: FollowUpComplete,
    current_user: dict = Depends(get_current_user),
):
    """
    Complete follow-up with mandatory outcome, remarks, and optional next scheduled follow-up.
    """
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot manage follow-ups. Please contact your assigned Executive.")
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Follow-up '{followup_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This follow-up has already been {doc.get('status')}.")
    await _assert_followup_access(db, doc, current_user)

    sched_dt = ensure_utc(doc.get("scheduled_at"))
    if sched_dt and sched_dt > now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can mark this follow-up as completed only after its scheduled date and time.",
        )

    effective_remarks = (payload.remarks or payload.notes or "").strip() or None

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"], "status": {"$ne": "completed"}},
        {
            "$set": {
                "status": "completed",
                "outcome": payload.outcome,
                "remarks": effective_remarks,
                "completed_at": now,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated_doc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This follow-up has already been completed. Please refresh to see the latest follow-ups.",
        )

    # Optional auto-creation of next scheduled follow-up
    if payload.next_followup_at:
        next_fid = await generate_followup_id(db)
        await db.followups.insert_one({
            "followup_id": next_fid,
            "entity_type": doc.get("entity_type", "enquiry"),
            "property_id": doc.get("property_id"),
            "property_label": doc.get("property_label"),
            "customer_id": doc.get("customer_id"),
            "customer_name": doc.get("customer_name"),
            "customer_phone": doc.get("customer_phone", ""),
            "enquiry_id": doc.get("enquiry_id"),
            "enquiry_requirement": doc.get("enquiry_requirement"),
            "scheduled_at": payload.next_followup_at,
            "responsible_employee": doc.get("responsible_employee"),
            "notes": payload.next_followup_notes or f"Follow-up after {doc['followup_id']}",
            "status": "scheduled",
            "created_by": user_id_str,
            "created_at": now,
            "updated_at": now,
        })

    # Recalculate derived enquiry timestamps only for enquiry follow-ups
    if doc.get("enquiry_id"):
        await recalculate_enquiry_followup_timestamps(db, doc["enquiry_id"])

    actor_name = current_user.get("full_name") or current_user.get("email") or "Staff"
    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")

    # Audit event
    await db.activity_events.insert_one({
        "event_type": "followup.completed",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": user_id_str,
        "actor_name": actor_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "outcome": payload.outcome,
            "remarks": payload.remarks,
            "message": f"Follow-up {doc['followup_id']} completed ({payload.outcome})" + (f": {payload.remarks}" if payload.remarks else ""),
        },
        "created_at": now,
    })

    return await followup_doc_to_response(db, updated_doc)


@router.patch("/{followup_id}", response_model=FollowUpResponse, summary="Edit follow-up notes, date/time, remarks or outcome")
async def update_followup(
    followup_id: str,
    payload: FollowUpUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Edit follow-up details in both Final and Trial apps."""
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Field Executives cannot edit follow-ups.",
        )

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Follow-up '{followup_id}' not found.",
        )
    await _assert_followup_access(db, doc, current_user)

    now = datetime.now(timezone.utc)
    update_fields: dict = {"updated_at": now, "updated_by": str(current_user["_id"])}
    if payload.notes is not None:
        clean_notes = payload.notes.strip()
        if len(clean_notes) < 2:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Notes must be at least 2 characters.")
        update_fields["notes"] = clean_notes
    if payload.scheduled_at is not None:
        sched_utc = ensure_utc(payload.scheduled_at)
        update_fields["scheduled_at"] = sched_utc
        if sched_utc and sched_utc > now and doc.get("status") == "completed":
            update_fields["status"] = "scheduled"
    if payload.remarks is not None:
        update_fields["remarks"] = payload.remarks.strip()
    if payload.outcome is not None:
        update_fields["outcome"] = payload.outcome.strip()

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"]},
        {"$set": update_fields},
        return_document=ReturnDocument.AFTER,
    )

    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")
    author_name = current_user.get("full_name") or current_user.get("email") or "User"
    await db.activity_events.insert_one({
        "event_type": "followup.updated",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": str(current_user["_id"]),
        "actor_name": author_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "updated_fields": [k for k in update_fields.keys() if k not in ("updated_at", "updated_by")],
            "message": f"Follow-up edited by {author_name}",
        },
        "created_at": now,
    })
    return await followup_doc_to_response(db, updated_doc)


@router.post("/{followup_id}/reschedule", response_model=FollowUpResponse)
async def reschedule_followup(
    followup_id: str,
    payload: FollowUpReschedule,
    current_user: dict = Depends(get_current_user),
):
    """Reschedule follow-up with mandatory reason."""
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot manage follow-ups. Please contact your assigned Executive.")
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Follow-up '{followup_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This follow-up has already been {doc.get('status')}.")
    await _assert_followup_access(db, doc, current_user)

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"]},
        {
            "$set": {
                "scheduled_at": payload.new_scheduled_at,
                "reschedule_reason": payload.reason,
                "status": "scheduled",
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    if doc.get("enquiry_id"):
        await recalculate_enquiry_followup_timestamps(db, doc["enquiry_id"])

    actor_name = current_user.get("full_name") or current_user.get("email") or "Staff"
    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")
    await db.activity_events.insert_one({
        "event_type": "followup.rescheduled",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": user_id_str,
        "actor_name": actor_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "reason": payload.reason,
            "new_scheduled_at": payload.new_scheduled_at.isoformat(),
            "message": f"Follow-up {doc['followup_id']} rescheduled by {actor_name}: {payload.reason}",
        },
        "created_at": now,
    })

    return await followup_doc_to_response(db, updated_doc)


@router.patch("/{followup_id}", response_model=FollowUpResponse, summary="Edit follow-up notes, date/time, remarks or outcome")
async def update_followup(
    followup_id: str,
    payload: FollowUpUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Edit follow-up details in both Final and Trial apps."""
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Field Executives cannot edit follow-ups.",
        )

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Follow-up '{followup_id}' not found.",
        )
    await _assert_followup_access(db, doc, current_user)

    now = datetime.now(timezone.utc)
    update_fields: dict = {"updated_at": now, "updated_by": str(current_user["_id"])}
    if payload.notes is not None:
        clean_notes = payload.notes.strip()
        if len(clean_notes) < 2:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Notes must be at least 2 characters.")
        update_fields["notes"] = clean_notes
    if payload.scheduled_at is not None:
        sched_utc = ensure_utc(payload.scheduled_at)
        update_fields["scheduled_at"] = sched_utc
        if sched_utc and sched_utc > now and doc.get("status") == "completed":
            update_fields["status"] = "scheduled"
    if payload.remarks is not None:
        update_fields["remarks"] = payload.remarks.strip()
    if payload.outcome is not None:
        update_fields["outcome"] = payload.outcome.strip()

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"]},
        {"$set": update_fields},
        return_document=ReturnDocument.AFTER,
    )

    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")
    author_name = current_user.get("full_name") or current_user.get("email") or "User"
    await db.activity_events.insert_one({
        "event_type": "followup.updated",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": str(current_user["_id"]),
        "actor_name": author_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "updated_fields": [k for k in update_fields.keys() if k not in ("updated_at", "updated_by")],
            "message": f"Follow-up edited by {author_name}",
        },
        "created_at": now,
    })
    return await followup_doc_to_response(db, updated_doc)


@router.post("/{followup_id}/cancel", response_model=FollowUpResponse)
async def cancel_followup(
    followup_id: str,
    payload: FollowUpCancel,
    current_user: dict = Depends(get_current_user),
):
    """Cancel follow-up with mandatory reason."""
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot manage follow-ups. Please contact your assigned Executive.")
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Follow-up '{followup_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This follow-up has already been {doc.get('status')}.")
    await _assert_followup_access(db, doc, current_user)

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"]},
        {
            "$set": {
                "status": "cancelled",
                "cancellation_reason": payload.reason,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    if doc.get("enquiry_id"):
        await recalculate_enquiry_followup_timestamps(db, doc["enquiry_id"])

    actor_name = current_user.get("full_name") or current_user.get("email") or "Staff"
    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")
    await db.activity_events.insert_one({
        "event_type": "followup.cancelled",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": user_id_str,
        "actor_name": actor_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "reason": payload.reason,
            "message": f"Follow-up {doc['followup_id']} cancelled by {actor_name}: {payload.reason}",
        },
        "created_at": now,
    })

    return await followup_doc_to_response(db, updated_doc)


@router.patch("/{followup_id}", response_model=FollowUpResponse, summary="Edit follow-up notes, date/time, remarks or outcome")
async def update_followup(
    followup_id: str,
    payload: FollowUpUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Edit follow-up details in both Final and Trial apps."""
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Field Executives cannot edit follow-ups.",
        )

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Follow-up '{followup_id}' not found.",
        )
    await _assert_followup_access(db, doc, current_user)

    now = datetime.now(timezone.utc)
    update_fields: dict = {"updated_at": now, "updated_by": str(current_user["_id"])}
    if payload.notes is not None:
        clean_notes = payload.notes.strip()
        if len(clean_notes) < 2:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Notes must be at least 2 characters.")
        update_fields["notes"] = clean_notes
    if payload.scheduled_at is not None:
        sched_utc = ensure_utc(payload.scheduled_at)
        update_fields["scheduled_at"] = sched_utc
        if sched_utc and sched_utc > now and doc.get("status") == "completed":
            update_fields["status"] = "scheduled"
    if payload.remarks is not None:
        update_fields["remarks"] = payload.remarks.strip()
    if payload.outcome is not None:
        update_fields["outcome"] = payload.outcome.strip()

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"]},
        {"$set": update_fields},
        return_document=ReturnDocument.AFTER,
    )

    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")
    author_name = current_user.get("full_name") or current_user.get("email") or "User"
    await db.activity_events.insert_one({
        "event_type": "followup.updated",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": str(current_user["_id"]),
        "actor_name": author_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "updated_fields": [k for k in update_fields.keys() if k not in ("updated_at", "updated_by")],
            "message": f"Follow-up edited by {author_name}",
        },
        "created_at": now,
    })
    return await followup_doc_to_response(db, updated_doc)


@router.post("/{followup_id}/note", response_model=FollowUpResponse, summary="Admin and Executive can append conversation notes on follow-up")
async def add_followup_note(
    followup_id: str,
    payload: FollowUpAddNote,
    current_user: dict = Depends(get_current_user),
):
    """
    Allow Admin or Executive to add notes or update discussion remarks on any follow-up.
    Appends with author name and timestamp for complete auditability.
    """
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot manage follow-ups. Please contact your assigned Executive.")
    if not payload.notes or len(payload.notes.strip()) < 2:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please add follow-up notes (at least 2 characters).")
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])
    author_name = current_user.get("full_name") or current_user.get("email") or "Agent"

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Follow-up '{followup_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This follow-up has already been {doc.get('status')}.")
    await _assert_followup_access(db, doc, current_user)

    timestamp_str = now.strftime("%d %b %Y, %I:%M %p")
    new_note_entry = f"[{timestamp_str} - {author_name}]: {payload.notes.strip()}"
    existing_notes = doc.get("notes", "")
    updated_notes = f"{existing_notes}\n{new_note_entry}" if existing_notes else new_note_entry

    update_fields: dict = {
        "notes": updated_notes,
        "updated_at": now,
    }
    if payload.outcome:
        update_fields["outcome"] = payload.outcome
    if payload.remarks:
        update_fields["remarks"] = payload.remarks

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"]},
        {"$set": update_fields},
        return_document=ReturnDocument.AFTER,
    )

    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")
    await db.activity_events.insert_one({
        "event_type": "followup.note_added",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": user_id_str,
        "actor_name": author_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "new_note": payload.notes.strip(),
            "message": f"Follow-up note added by {author_name}: {payload.notes.strip()}",
        },
        "created_at": now,
    })

    return await followup_doc_to_response(db, updated_doc)


@router.patch("/{followup_id}", response_model=FollowUpResponse, summary="Edit follow-up notes, date/time, remarks or outcome")
async def update_followup(
    followup_id: str,
    payload: FollowUpUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Edit follow-up details in both Final and Trial apps."""
    db = get_database()
    if (current_user.get("role") or "").lower() == "field_executive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Field Executives cannot edit follow-ups.",
        )

    doc = await get_followup_doc(db, followup_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Follow-up '{followup_id}' not found.",
        )
    await _assert_followup_access(db, doc, current_user)

    now = datetime.now(timezone.utc)
    update_fields: dict = {"updated_at": now, "updated_by": str(current_user["_id"])}
    if payload.notes is not None:
        clean_notes = payload.notes.strip()
        if len(clean_notes) < 2:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Notes must be at least 2 characters.")
        update_fields["notes"] = clean_notes
    if payload.scheduled_at is not None:
        sched_utc = ensure_utc(payload.scheduled_at)
        update_fields["scheduled_at"] = sched_utc
        if sched_utc and sched_utc > now and doc.get("status") == "completed":
            update_fields["status"] = "scheduled"
    if payload.remarks is not None:
        update_fields["remarks"] = payload.remarks.strip()
    if payload.outcome is not None:
        update_fields["outcome"] = payload.outcome.strip()

    updated_doc = await db.followups.find_one_and_update(
        {"_id": doc["_id"]},
        {"$set": update_fields},
        return_document=ReturnDocument.AFTER,
    )

    target_entity_type = "property" if doc.get("entity_type") == "property" else "enquiry"
    target_entity_id = doc.get("property_id") if target_entity_type == "property" else doc.get("enquiry_id")
    author_name = current_user.get("full_name") or current_user.get("email") or "User"
    await db.activity_events.insert_one({
        "event_type": "followup.updated",
        "entity_type": target_entity_type,
        "entity_id": target_entity_id or doc["followup_id"],
        "actor_id": str(current_user["_id"]),
        "actor_name": author_name,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "followup_id": doc["followup_id"],
            "updated_fields": [k for k in update_fields.keys() if k not in ("updated_at", "updated_by")],
            "message": f"Follow-up edited by {author_name}",
        },
        "created_at": now,
    })
    return await followup_doc_to_response(db, updated_doc)
