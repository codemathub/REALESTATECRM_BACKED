import re
from datetime import datetime, timezone, timedelta
from typing import List, Optional
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pymongo import ReturnDocument

from backend.app.core.deps import get_current_user, get_current_user_and_session, require_admin, require_roles, is_trial_context
from backend.app.core.database import get_database
from backend.app.core.datetime_utils import ensure_utc
from backend.app.schemas.visit import (
    VisitCreate,
    VisitComplete,
    VisitReschedule,
    VisitCancel,
    VisitReassign,
    VisitMobileVisibilityUpdate,
    VisitResponse,
    VisitsListResponse,
)
from backend.app.schemas.deal import DealResponse
from backend.app.services.property_service import log_activity
from backend.app.services.sequence_service import generate_visit_id, generate_deal_id
from backend.app.services.schedule_guard import check_assignee_time_conflict
from backend.app.services.notification_service import create_in_app_notification, broadcast_notification
from backend.app.api.v1.endpoints.properties import get_property_doc
from backend.app.api.v1.endpoints.enquiries import get_enquiry_doc


router = APIRouter()


async def get_visit_doc(db, visit_id: str):
    """Fetch visit by sequential visit_id or MongoDB _id."""
    query = {"visit_id": visit_id}
    if ObjectId.is_valid(visit_id):
        query = {"$or": [{"visit_id": visit_id}, {"_id": ObjectId(visit_id)}]}
    return await db.visits.find_one(query)


async def visit_doc_to_response(db, doc: dict, strip_financials: bool = False) -> VisitResponse:
    assigned_name = None
    if doc.get("assigned_to"):
        assigned_user = await db.users.find_one({
            "$or": [
                {"_id": ObjectId(doc["assigned_to"]) if ObjectId.is_valid(doc["assigned_to"]) else None},
                {"email": doc["assigned_to"]},
            ]
        })
        if assigned_user:
            assigned_name = assigned_user.get("full_name") or assigned_user.get("email")

    claimed_by_name = None
    if doc.get("claimed_by"):
        claimed_user = await db.users.find_one({
            "$or": [
                {"_id": ObjectId(doc["claimed_by"]) if ObjectId.is_valid(doc["claimed_by"]) else None},
                {"email": doc["claimed_by"]},
            ]
        })
        if claimed_user:
            claimed_by_name = claimed_user.get("full_name") or claimed_user.get("email")

    # Timezone normalization: ensure UTC tzinfo so serialization outputs trailing 'Z'
    scheduled_dt = ensure_utc(doc.get("scheduled_at"))

    # Inherit Customer Mobile visibility from Enquiry and Owner Mobile visibility from Inventory (or Visit for External)
    enq_doc = await db.enquiries.find_one({"enquiry_id": doc["enquiry_id"]}) if doc.get("enquiry_id") else None
    active_or_won_mtg = await db.meetings.find_one({
        "enquiry_id": doc.get("enquiry_id"),
        "status": {"$in": ["scheduled", "confirmed", "rescheduled", "meeting_followup", "deal_closed"]},
    }, {"_id": 1}) if doc.get("enquiry_id") else None
    is_ext = doc.get("property_id") == "OTHER"
    prop_doc = (await db.properties.find_one({"property_id": doc["property_id"]})) if (not is_ext and doc.get("property_id")) else None

    allow_cust_mob = bool((enq_doc or {}).get("allow_customer_mobile", doc.get("allow_customer_mobile", True)))
    if is_ext:
        allow_own_mob = bool(doc.get("allow_external_owner_mobile", doc.get("allow_owner_mobile", True)))
    else:
        allow_own_mob = bool((prop_doc or {}).get("allow_owner_mobile", doc.get("allow_owner_mobile", True)))

    raw_owner_phone = doc.get("external_owner_phone") or doc.get("owner_phone") or (prop_doc or {}).get("owner_phone")
    visible_customer_phone = doc.get("customer_phone", "") if (not strip_financials or allow_cust_mob) else ""
    visible_owner_phone = raw_owner_phone if (not strip_financials or allow_own_mob) else None

    return VisitResponse(
        id=str(doc["_id"]),
        visit_id=doc["visit_id"],
        customer_id=doc.get("customer_id"),
        customer_name=doc.get("customer_name", "Unknown"),
        customer_phone=visible_customer_phone,
        enquiry_id=doc["enquiry_id"],
        property_id=doc["property_id"],
        property_society=doc.get("property_society", ""),
        property_bhk=doc.get("property_bhk"),
        property_location=doc.get("property_location", ""),
        property_amount=0.0 if strip_financials else float(doc.get("property_amount", 0.0)),
        property_transaction_type=doc.get("property_transaction_type", "rent"),
        scheduled_at=scheduled_dt,
        assigned_to=doc.get("assigned_to"),
        assigned_name=assigned_name,
        claim_status=doc.get("claim_status", "direct_assigned"),
        claimed_by=doc.get("claimed_by"),
        claimed_by_name=claimed_by_name,
        claimed_at=ensure_utc(doc.get("claimed_at")),
        status=doc.get("status", "scheduled"),
        confirmed_at=ensure_utc(doc.get("confirmed_at")),
        visit_mode=doc.get("visit_mode"),
        external_property_label=doc.get("external_property_label"),
        external_property_source=doc.get("external_property_source"),
        external_property_id=doc.get("external_property_id"),
        external_property_details=doc.get("external_property_details"),
        external_owner_name=doc.get("external_owner_name"),
        external_owner_phone=visible_owner_phone if is_ext else None,
        external_furnishing=doc.get("external_furnishing"),
        owner_name=doc.get("owner_name") or doc.get("external_owner_name"),
        owner_phone=visible_owner_phone,
        unit_number=doc.get("unit_number"),
        furnishing=doc.get("furnishing") or doc.get("external_furnishing"),
        area_sqft=doc.get("area_sqft"),
        allow_customer_mobile=allow_cust_mob,
        allow_owner_mobile=allow_own_mob,
        allow_external_owner_mobile=bool(doc.get("allow_external_owner_mobile", True)),
        outcome=doc.get("outcome"),
        remarks=doc.get("remarks"),
        reschedule_reason=doc.get("reschedule_reason"),
        cancellation_reason=doc.get("cancellation_reason"),
        enquiry_status=(enq_doc or {}).get("status"),
        has_active_meeting=bool(active_or_won_mtg),
        created_by=str(doc.get("created_by", "")),
        created_at=ensure_utc(doc.get("created_at")) or datetime.now(timezone.utc),
        updated_at=ensure_utc(doc.get("updated_at")) or datetime.now(timezone.utc),
    )


@router.post("", response_model=VisitResponse, status_code=status.HTTP_201_CREATED)
async def create_visit(
    payload: VisitCreate,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
    auth_data: dict = Depends(get_current_user_and_session),
):
    """
    PRD Section 5.11: Schedule visit for an enquiry and property.
    - Admin can directly assign or post to Open Claim Pool (assigned_to=None).
    - Executive schedules directly assigned to self.
    """
    db = get_database()
    now = datetime.now(timezone.utc)

    # 1. Verify Enquiry
    enquiry = await get_enquiry_doc(db, payload.enquiry_id)
    if not enquiry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Enquiry '{payload.enquiry_id}' not found.",
        )

    # 1b. Always block visit scheduling for enquiries in Closing/Closed/Aborted or with a successful meeting
    if enquiry.get("status") in ("deal_closed", "closing", "closing_initiated", "fulfilled", "aborted"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A deal is already in Closing or Closed for this enquiry. Scheduling is locked unless the deal is aborted.",
        )
    enq_deal_or_win = await db.deals.find_one({"enquiry_id": enquiry["enquiry_id"], "deal_stage": {"$in": ["closing", "closed"]}}) or await db.meetings.find_one({"enquiry_id": enquiry["enquiry_id"], "status": "deal_closed"})
    if enq_deal_or_win:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This enquiry already has a successful meeting or closing deal. Scheduling is locked unless aborted.",
        )

    # 2. Verify Property (or allow OTHER external property in Final only)
    is_other_prop = payload.property_id.strip().upper() == "OTHER"
    if is_other_prop and is_trial_context(auth_data.get("session")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="External visits are not available in the Trial app.",
        )
    prop = None
    if not is_other_prop:
        prop = await get_property_doc(db, payload.property_id)
        if not prop:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Property '{payload.property_id}' not found.",
            )
        if prop.get("status") != "available":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"This property is not available for visits because its status is currently {str(prop.get('status') or 'unavailable').replace('_', ' ')}.",
            )
        # Guard 1: Allow only ONE visit per enquiry + property (can reschedule existing, cannot schedule a second)
        dup_visit = await db.visits.find_one({
            "enquiry_id": enquiry["enquiry_id"],
            "property_id": prop["property_id"],
        })
        if dup_visit:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A visit is already scheduled for this customer and property. Please reschedule the existing visit instead.",
            )

        # Guard 1b: Block visit scheduling if a Deal is in Closing or Closed or a Meeting was marked Successful
        if enquiry.get("status") in ("deal_closed", "closing", "closing_initiated", "fulfilled", "aborted") or prop.get("status") in ("rented", "sold", "reserved", "archived", "unavailable"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A deal is already in Closing or Closed for this enquiry/property. Scheduling is locked unless the deal is aborted.",
            )
        enq_deal_or_win = await db.deals.find_one({"enquiry_id": enquiry["enquiry_id"], "deal_stage": {"$in": ["closing", "closed"]}}) or await db.meetings.find_one({"enquiry_id": enquiry["enquiry_id"], "status": "deal_closed"})
        if enq_deal_or_win:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This enquiry already has a successful meeting or closing deal. Scheduling is locked unless aborted.",
            )
        prop_deal_or_win = await db.deals.find_one({"property_id": prop["property_id"], "deal_stage": {"$in": ["closing", "closed"]}}) or await db.meetings.find_one({"property_id": prop["property_id"], "status": "deal_closed"})
        if prop_deal_or_win:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This property already has a successful meeting or closing deal. Scheduling is locked unless aborted.",
            )

        # Guard 1c: Block visit scheduling if an active Meeting is already scheduled for this customer + property
        active_meeting = await db.meetings.find_one({
            "enquiry_id": enquiry["enquiry_id"],
            "property_id": prop["property_id"],
            "status": {"$in": ["scheduled", "confirmed", "rescheduled", "meeting_followup"]},
        })
        if active_meeting:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An active meeting is already scheduled for this customer and property. You cannot schedule a new visit while the meeting is active.",
            )

    user_role = current_user.get("role", "executive")
    user_id_str = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"

    # 3. Determine assignment & claim status from visit_mode
    visit_mode = payload.visit_mode or ("assign" if payload.assigned_to else "self")
    if visit_mode == "open":
        assigned_to = None
        claim_status = "unclaimed"
    elif visit_mode == "assign" and payload.assigned_to:
        assigned_to = payload.assigned_to
        claim_status = "direct_assigned"
    else:
        assigned_to = payload.assigned_to or user_id_str
        claim_status = "direct_assigned"

    visit_id = await generate_visit_id(db)

    scheduled_utc = payload.scheduled_at.replace(tzinfo=timezone.utc) if payload.scheduled_at.tzinfo is None else payload.scheduled_at.astimezone(timezone.utc)
    if scheduled_utc < now - timedelta(minutes=2):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot schedule a visit for a past date or time. Please choose a future date and time.",
        )

    await check_assignee_time_conflict(db, assigned_to, scheduled_utc)

    prop_id_val = "OTHER" if is_other_prop else prop["property_id"]
    prop_soc_val = (payload.external_property_label or "Other / External Property") if is_other_prop else prop.get("society_name", "")

    is_admin_actor = user_role in ("super_admin", "admin")
    visit_doc = {
        "visit_id": visit_id,
        "customer_id": enquiry.get("customer_id"),
        "customer_name": enquiry.get("customer_name", "Customer"),
        "customer_phone": enquiry.get("customer_phone", ""),
        "enquiry_id": enquiry["enquiry_id"],
        "property_id": prop_id_val,
        "property_society": prop_soc_val,
        "property_bhk": None if is_other_prop else (prop.get("property_type") or prop.get("bhk")),
        "property_location": "" if is_other_prop else prop.get("location", ""),
        "property_amount": 0.0 if is_other_prop else float(prop.get("expected_amount", 0.0)),
        "property_transaction_type": enquiry.get("transaction_type", "rent") if is_other_prop else prop.get("transaction_type", "rent"),
        "scheduled_at": scheduled_utc,
        "assigned_to": assigned_to,
        "visit_mode": visit_mode,
        "external_property_label": payload.external_property_label if is_other_prop else None,
        "external_property_source": payload.external_property_source if is_other_prop else None,
        "external_property_id": payload.external_property_id if is_other_prop else None,
        "external_property_details": payload.external_property_details if is_other_prop else None,
        "external_owner_name": payload.external_owner_name if is_other_prop else None,
        "external_owner_phone": payload.external_owner_phone if is_other_prop else None,
        "external_furnishing": payload.external_furnishing if is_other_prop else None,
        "owner_name": ((payload.external_owner_name or payload.external_property_source) if is_other_prop else prop.get("owner_name")),
        "owner_phone": (payload.external_owner_phone if is_other_prop else prop.get("owner_phone")),
        "unit_number": (payload.external_property_id if is_other_prop else prop.get("unit_number")),
        "furnishing": (payload.external_furnishing if is_other_prop else prop.get("furnishing")),
        "area_sqft": (None if is_other_prop else prop.get("area_sqft")),
        "allow_customer_mobile": bool(enquiry.get("allow_customer_mobile", True)),
        "allow_owner_mobile": (bool(payload.allow_external_owner_mobile) if is_admin_actor else True) if is_other_prop else bool(prop.get("allow_owner_mobile", True)),
        "allow_external_owner_mobile": (bool(payload.allow_external_owner_mobile) if is_admin_actor else True) if is_other_prop else True,
        "claim_status": claim_status,
        "claimed_by": None,
        "claimed_at": None,
        "status": "scheduled",
        "notes": payload.notes,
        "created_by": user_id_str,
        "created_at": now,
        "updated_at": now,
    }

    result = await db.visits.insert_one(visit_doc)
    visit_doc["_id"] = result.inserted_id

    # Final App: auto-update enquiry status to visit_scheduled (Trial stays manual-only)
    if not (is_trial_context(auth_data.get("session")) or settings.APP_MODE == "trial"):
        if enquiry.get("status") in ("new", "contacted", "follow_up", "on_hold"):
            await db.enquiries.update_one(
                {"enquiry_id": enquiry["enquiry_id"]},
                {"$set": {"status": "visit_scheduled", "updated_at": now}},
            )

    # Notification & Push Alert
    if assigned_to and assigned_to != user_id_str:
        await create_in_app_notification(
            db=db,
            user_id=assigned_to,
            title=f"Site Visit Assigned: {prop_soc_val or 'Property'}",
            body=f"Visit scheduled for {payload.scheduled_at} with {enquiry.get('customer_name', 'client')}.",
            notification_type="visit_assigned",
            entity_type="visit",
            entity_id=visit_id,
        )
    elif claim_status == "unclaimed":
        await broadcast_notification(
            db=db,
            target_roles=["executive", "field_executive"],
            title="Open Visit Claim Available",
            body=f"New visit at {prop_soc_val or 'Property'} available in claim pool.",
            notification_type="visit_claim",
            entity_type="visit",
            entity_id=visit_id,
        )

    # Record Audit Events on visit, enquiry, and property
    await log_activity(
        db=db,
        event_type="visit.created",
        entity_type="visit",
        entity_id=visit_id,
        actor_id=user_id_str,
        actor_name=actor_name,
        actor_role=user_role,
        details={
            "enquiry_id": enquiry["enquiry_id"],
            "property_id": prop_id_val,
            "claim_status": claim_status,
            "visit_mode": visit_mode,
            "assigned_to": assigned_to,
            "external_property_source": payload.external_property_source if is_other_prop else None,
            "external_property_id": payload.external_property_id if is_other_prop else None,
            "external_property_details": payload.external_property_details if is_other_prop else None,
            "message": (
                f"Visit {visit_id} scheduled at {prop_soc_val}"
                + (f" (From: {payload.external_property_source}, ID: {payload.external_property_id} — {payload.external_property_details})" if is_other_prop and (payload.external_property_source or payload.external_property_details) else "")
            ),
        },
    )
    await log_activity(
        db=db,
        event_type="visit.created",
        entity_type="enquiry",
        entity_id=enquiry["enquiry_id"],
        actor_id=user_id_str,
        actor_name=actor_name,
        actor_role=user_role,
        details={
            "visit_id": visit_id,
            "property_id": prop_id_val,
            "external_property_source": payload.external_property_source,
            "external_property_id": payload.external_property_id,
            "external_property_details": payload.external_property_details,
            "message": (
                f"Visit {visit_id} scheduled at {prop_soc_val}"
                + (f" (From: {payload.external_property_source}, ID: {payload.external_property_id} — {payload.external_property_details})" if is_other_prop and (payload.external_property_source or payload.external_property_details) else "")
            ),
        },
    )
    if not is_other_prop:
        await log_activity(
            db=db,
            event_type="visit.created",
            entity_type="property",
            entity_id=prop_id_val,
            actor_id=user_id_str,
            actor_name=actor_name,
            actor_role=user_role,
            details={"visit_id": visit_id, "enquiry_id": enquiry["enquiry_id"], "customer_name": enquiry.get("customer_name"), "message": f"Visit {visit_id} scheduled for {enquiry.get('customer_name')}"},
        )

    return await visit_doc_to_response(db, visit_doc)


@router.get("", response_model=VisitsListResponse)
async def list_visits(
    status_filter: Optional[str] = Query(None, alias="status"),
    tab: Optional[str] = Query(None, description="today | upcoming | total | completed | history"),
    month: Optional[str] = Query(None, description="YYYY-MM month filter"),
    claim_status: Optional[str] = Query(None),
    my_visits: bool = Query(False),
    open_claims_only: bool = Query(False),
    date_filter: Optional[str] = Query(None, alias="date"),
    tz_offset: int = Query(330, description="Client timezone offset in minutes east of UTC (default 330 for IST)"),
    search: Optional[str] = Query(None),
    property_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=100),
    skip: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    """
    List scheduled visits with filtering by status, assignment, and open claiming pool.
    """
    db = get_database()
    query = {}
    user_id_str = str(current_user["_id"])
    user_role = current_user.get("role", "executive")

    if property_id:
        query["property_id"] = property_id

    if tab == "total":
        query["status"] = {"$nin": ["completed", "cancelled"]}
    elif tab == "today":
        local_tz = timezone(timedelta(minutes=tz_offset))
        local_now = datetime.now(local_tz)
        local_today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        t_start = local_today_start.astimezone(timezone.utc)
        t_end = t_start + timedelta(days=1)
        query["status"] = {"$nin": ["completed", "cancelled"]}
        query["scheduled_at"] = {"$gte": t_start, "$lt": t_end}
    elif tab == "upcoming":
        local_tz = timezone(timedelta(minutes=tz_offset))
        local_now = datetime.now(local_tz)
        local_today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        t_end = (local_today_start + timedelta(days=1)).astimezone(timezone.utc)
        query["status"] = {"$nin": ["completed", "cancelled"]}
        query["scheduled_at"] = {"$gte": t_end}
    elif tab == "completed":
        query["status"] = "completed"
        closed_enqs = await db.enquiries.find(
            {"status": {"$in": ["deal_closed", "fulfilled", "aborted", "cancelled"]}},
            {"enquiry_id": 1},
        ).to_list(length=1000)
        closed_eids = [e["enquiry_id"] for e in closed_enqs if e.get("enquiry_id")]
        if closed_eids:
            query["enquiry_id"] = {"$nin": closed_eids}
    elif tab == "history":
        pass

    if month and len(month) == 7 and "-" in month:
        try:
            yr, mo = map(int, month.split("-"))
            m_start = datetime(yr, mo, 1, tzinfo=timezone.utc)
            m_end = datetime(yr + (1 if mo == 12 else 0), 1 if mo == 12 else mo + 1, 1, tzinfo=timezone.utc)
            query["scheduled_at"] = {"$gte": m_start, "$lt": m_end}
        except Exception:
            pass

    if open_claims_only:
        query["claim_status"] = "unclaimed"
    elif claim_status:
        query["claim_status"] = claim_status

    and_clauses: list = []
    if user_role == "field_executive":
        if not open_claims_only:
            and_clauses.append({
                "$or": [
                    {"assigned_to": user_id_str},
                    {"claimed_by": user_id_str},
                ]
            })
    elif user_role == "executive":
        if not open_claims_only:
            and_clauses.append({
                "$or": [
                    {"assigned_to": user_id_str},
                    {"claimed_by": user_id_str},
                    {"created_by": user_id_str},
                ]
            })
    elif my_visits:
        and_clauses.append({
            "$or": [
                {"assigned_to": user_id_str},
                {"claimed_by": user_id_str},
            ]
        })

    if status_filter and status_filter.lower() != "all":
        if "," in status_filter:
            query["status"] = {"$in": [s.strip().lower() for s in status_filter.split(",")]}
        elif status_filter.lower() == "active":
            query["status"] = {"$in": ["scheduled", "rescheduled", "in_progress"]}
        else:
            query["status"] = status_filter.lower()

    if date_filter:
        try:
            local_tz = timezone(timedelta(minutes=tz_offset))
            local_start = datetime.strptime(date_filter, "%Y-%m-%d").replace(tzinfo=local_tz)
            start_utc = local_start.astimezone(timezone.utc)
            end_utc = start_utc + timedelta(days=1)
            and_clauses.append({
                "scheduled_at": {"$gte": start_utc, "$lt": end_utc}
            })
        except ValueError:
            pass

    if search:
        s_clean = search.strip()
        escaped = re.escape(s_clean)
        and_clauses.append({
            "$or": [
                {"visit_id": {"$regex": escaped, "$options": "i"}},
                {"customer_name": {"$regex": escaped, "$options": "i"}},
                {"property_id": {"$regex": escaped, "$options": "i"}},
                {"property_society": {"$regex": escaped, "$options": "i"}},
            ]
        })

    if and_clauses:
        query["$and"] = and_clauses

    total = await db.visits.count_documents(query)
    docs = await db.visits.find(query).sort([("scheduled_at", -1), ("created_at", -1)]).skip(skip).limit(limit).to_list(length=limit)

    is_field = user_role == "field_executive"
    items = [await visit_doc_to_response(db, d, strip_financials=is_field) for d in docs]

    # Compute operational KPI metrics using exact local day boundaries
    open_claims_count = await db.visits.count_documents({"claim_status": "unclaimed", "status": "scheduled"})
    local_tz = timezone(timedelta(minutes=tz_offset))
    local_now = datetime.now(local_tz)
    today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    today_end = today_start + timedelta(days=1)
    today_query: dict = {
        "scheduled_at": {"$gte": today_start, "$lt": today_end},
        "status": {"$in": ["scheduled", "confirmed", "rescheduled", "claimed", "in_progress"]},
    }
    if user_role in ("executive", "field_executive"):
        today_query["$or"] = [{"assigned_to": user_id_str}, {"claimed_by": user_id_str}]
    today_visits_count = await db.visits.count_documents(today_query)

    return VisitsListResponse(
        items=items,
        total=total,
        open_claims_count=open_claims_count,
        today_visits_count=today_visits_count,
    )


async def _assert_visit_access(db, doc: dict, current_user: dict, action: str = "view") -> None:
    user_role = (current_user.get("role") or "executive").lower()
    if user_role in ("super_admin", "admin"):
        return
    user_id_str = str(current_user["_id"])
    if user_role == "field_executive":
        is_mine = str(doc.get("assigned_to") or "") == user_id_str or str(doc.get("claimed_by") or "") == user_id_str
        is_open_view = action == "view" and doc.get("claim_status") == "unclaimed"
        if not (is_mine or is_open_view):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only view or update visits assigned to you.",
            )
        return
    # executive
    is_mine = (
        str(doc.get("assigned_to") or "") == user_id_str
        or str(doc.get("claimed_by") or "") == user_id_str
        or str(doc.get("created_by") or "") == user_id_str
    )
    if is_mine or (action == "view" and doc.get("claim_status") == "unclaimed"):
        return
    enq = await get_enquiry_doc(db, doc["enquiry_id"]) if doc.get("enquiry_id") else None
    enq_owner = (enq or {}).get("claimed_by") or (enq or {}).get("assigned_to") or (enq or {}).get("responsible_employee_id")
    if enq_owner and str(enq_owner) == user_id_str:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only the assigned Executive or Admin can view or update this visit.",
    )


@router.get("/busy-slots")
async def get_busy_slots(
    date: str = Query(..., description="YYYY-MM-DD local date"),
    assignee_id: Optional[str] = Query(None, description="Executive or Field Executive user ID"),
    current_user: dict = Depends(get_current_user),
):
    """Return active visit and meeting timestamps for an assignee on a given date."""
    db = get_database()
    uid = (assignee_id or str(current_user["_id"])).strip()
    try:
        day_start = datetime.strptime(date.strip()[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc) - timedelta(hours=6)
        day_end = day_start + timedelta(hours=36)
    except Exception:
        return {"busy_times": []}

    v_docs = await db.visits.find(
        {
            "assigned_to": uid,
            "status": {"$in": ["scheduled", "confirmed", "rescheduled", "claimed"]},
            "scheduled_at": {"$gte": day_start, "$lte": day_end},
        },
        {"scheduled_at": 1},
    ).to_list(length=100)

    m_docs = await db.meetings.find(
        {
            "responsible_user_id": uid,
            "status": {"$in": ["scheduled", "rescheduled"]},
            "scheduled_at": {"$gte": day_start, "$lte": day_end},
        },
        {"scheduled_at": 1},
    ).to_list(length=100)

    busy = []
    for d in [*v_docs, *m_docs]:
        dt = ensure_utc(d.get("scheduled_at"))
        if dt:
            busy.append(dt.isoformat())
    return {"busy_times": busy}


@router.get("/{visit_id}", response_model=VisitResponse)
async def get_visit(
    visit_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Retrieve single visit record."""
    db = get_database()
    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Visit '{visit_id}' not found.",
        )
    await _assert_visit_access(db, doc, current_user, action="view")
    return await visit_doc_to_response(db, doc, strip_financials=(current_user.get("role") == "field_executive"))


@router.post("/{visit_id}/claim", response_model=VisitResponse)
async def claim_visit(
    visit_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    PRD Section 5.11 & REQ-VIS-01:
    Atomic conditional claim operation.
    Only the first eligible claimant wins; race conditions return 409 Conflict.
    """
    db = get_database()
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    # Atomic find_one_and_update condition
    updated_doc = await db.visits.find_one_and_update(
        {
            "$or": [{"visit_id": visit_id}, {"_id": ObjectId(visit_id) if ObjectId.is_valid(visit_id) else None}],
            "claim_status": "unclaimed",
        },
        {
            "$set": {
                "claim_status": "claimed",
                "claimed_by": user_id_str,
                "assigned_to": user_id_str,
                "claimed_at": now,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    if not updated_doc:
        # Check if visit exists to return accurate error code
        existing = await get_visit_doc(db, visit_id)
        if not existing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Visit '{visit_id}' does not exist.",
            )
        # Already claimed or direct assigned
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This visit has already been accepted by another executive or is no longer available.",
        )

    # Record Audit Event
    await db.activity_events.insert_one({
        "event_type": "visit.claimed",
        "entity_type": "visit",
        "entity_id": updated_doc["visit_id"],
        "actor_id": user_id_str,
        "actor_role": current_user.get("role", "executive"),
        "details": {"claimed_at": now.isoformat()},
        "created_at": now,
    })

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title=f"Visit Claimed: {updated_doc.get('property_society') or updated_doc.get('property_id')}",
        body=f"Claimed by {current_user.get('full_name', 'Executive')} for {updated_doc.get('customer_name')}.",
        notification_type="visit_claimed",
        entity_type="visit",
        entity_id=updated_doc["visit_id"],
    )

    return await visit_doc_to_response(db, updated_doc)


@router.post("/{visit_id}/complete", response_model=VisitResponse)
async def complete_visit(
    visit_id: str,
    payload: VisitComplete,
    current_user: dict = Depends(get_current_user),
):
    """Mark a scheduled visit as completed."""
    db = get_database()
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This visit has already been {doc.get('status')}.")

    if not (payload.outcome and payload.outcome.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please select a visit outcome before completing the visit.",
        )

    # Guard 3: Visit cannot be marked completed before its scheduled time
    sched_dt = ensure_utc(doc.get("scheduled_at"))
    if sched_dt and now < sched_dt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can mark this visit as completed only after its scheduled time.",
        )

    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    if actor_role == "executive":
        await _assert_visit_access(db, doc, current_user, action="cancel")

    # Addendum Rule 3: Mandatory visit notes when Field Executive marks Visit Completed
    if actor_role == "field_executive" and not (payload.remarks and len(payload.remarks.strip()) >= 3):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please add visit notes (at least 3 characters) before completing the visit.",
        )

    updated_doc = await db.visits.find_one_and_update(
        {"_id": doc["_id"], "status": {"$ne": "completed"}},
        {
            "$set": {
                "status": "completed",
                "outcome": payload.outcome,
                "remarks": payload.remarks,
                "completed_at": now,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated_doc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This visit has already been completed.")

    # Dual Deal Sync: Only Admin/Executive (NEVER field_executive) can trigger deal closure from visit
    outcome_str = (payload.outcome or "").lower()
    if actor_role != "field_executive" and any(k in outcome_str for k in ["deal closed", "booked", "closed", "rented", "sold", "won"]):
        enquiry = await get_enquiry_doc(db, doc["enquiry_id"])
        prop = await db.properties.find_one({"property_id": doc["property_id"].upper()})
        if prop and enquiry:
            trans_type = enquiry.get("transaction_type", "rent").lower()
            target_prop_status = "rented" if trans_type == "rent" else "sold"
            await db.properties.update_one(
                {"property_id": prop["property_id"]},
                {"$set": {"status": target_prop_status, "is_external": False, "closed_deal_at": now, "closed_enquiry_id": enquiry["enquiry_id"], "updated_at": now}},
            )
            # Final App: auto-update enquiry status to deal_closed (Trial stays manual-only)
            if not (is_trial_context(auth_data.get("session")) or settings.APP_MODE == "trial"):
                await db.enquiries.update_one(
                    {"enquiry_id": enquiry["enquiry_id"]},
                    {"$set": {"status": "deal_closed", "updated_at": now}},
                )
            await broadcast_notification(
                db=db,
                target_roles=["super_admin", "admin"],
                title="Field Visit Converted to Deal! 🏆",
                body=f"Visit #{doc['visit_id']} outcome: {payload.outcome}. Property {prop['property_id']} marked as {target_prop_status.capitalize()}.",
                notification_type="deal_closed",
                entity_type="visit",
                entity_id=doc["visit_id"],
            )

    # Addendum Rule 2: Notify assigning Executive on Field Executive outcome (e.g. Need Another Unit / Ready for Meeting)
    if actor_role == "field_executive":
        assigner_id = doc.get("created_by")
        if not assigner_id:
            enq_doc = await get_enquiry_doc(db, doc["enquiry_id"])
            assigner_id = (enq_doc or {}).get("claimed_by") or (enq_doc or {}).get("assigned_to")
        if assigner_id:
            await create_in_app_notification(
                db=db,
                user_id=str(assigner_id),
                title=f"Visit #{doc['visit_id']} Outcome: {payload.outcome}",
                body=f"{actor_name} completed visit for {doc.get('customer_name')} ({doc.get('property_society') or doc.get('property_id')}). Notes: {payload.remarks}",
                notification_type="visit_outcome",
                entity_type="enquiry",
                entity_id=doc["enquiry_id"],
            )

    await log_activity(
        db=db,
        event_type="visit.completed",
        entity_type="visit",
        entity_id=doc["visit_id"],
        actor_id=user_id_str,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"outcome": payload.outcome, "remarks": payload.remarks},
    )

    await log_activity(
        db=db,
        event_type="visit.completed",
        entity_type="enquiry",
        entity_id=doc["enquiry_id"],
        actor_id=user_id_str,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"visit_id": doc["visit_id"], "property_id": doc.get("property_id"), "outcome": payload.outcome, "remarks": payload.remarks, "message": f"Visit {doc['visit_id']} completed: {payload.outcome}"},
    )
    if doc.get("property_id") and doc["property_id"] != "OTHER":
        await log_activity(
            db=db,
            event_type="visit.completed",
            entity_type="property",
            entity_id=doc["property_id"],
            actor_id=user_id_str,
            actor_name=actor_name,
            actor_role=actor_role,
            details={"visit_id": doc["visit_id"], "enquiry_id": doc.get("enquiry_id"), "outcome": payload.outcome, "message": f"Visit {doc['visit_id']} completed: {payload.outcome}"},
        )

    # Final App: auto-abort enquiry status when visit outcome is Not Interested (Trial stays manual-only)
    if any(k in outcome_str for k in ["not interested", "disliked", "abort"]):
        abort_reason = payload.remarks or payload.outcome or "Client Not Interested after site visit"
        if not (is_trial_context(auth_data.get("session")) or settings.APP_MODE == "trial"):
            await db.enquiries.update_one(
                {"enquiry_id": doc["enquiry_id"]},
                {"$set": {"status": "aborted", "abort_reason": abort_reason, "updated_at": now}},
            )
        await log_activity(
            db=db,
            event_type="visit.not_interested",
            entity_type="enquiry",
            entity_id=doc["enquiry_id"],
            actor_id=user_id_str,
            actor_name=actor_name,
            actor_role=actor_role,
            details={"visit_id": doc["visit_id"], "reason": abort_reason, "message": f"Visit {doc['visit_id']} outcome: {abort_reason} (enquiry status unchanged — update manually)"},
        )

    # Notify Executive to schedule a Meeting if Field Sales / user marked Ready for Meeting or Interested
    if any(k in outcome_str for k in ["meeting", "interested", "ready"]):
        enquiry = await get_enquiry_doc(db, doc["enquiry_id"])
        exec_id = (enquiry or {}).get("claimed_by") or (enquiry or {}).get("assigned_to") or (enquiry or {}).get("created_by")
        if exec_id and exec_id != user_id_str:
            await create_in_app_notification(
                db=db,
                user_id=exec_id,
                title=f"Schedule Meeting: {doc.get('customer_name')}",
                body=f"{actor_name} marked visit {doc['visit_id']} as '{payload.outcome}'. Please schedule a meeting with the client.",
                notification_type="meeting_requested",
                entity_type="enquiry",
                entity_id=doc["enquiry_id"],
            )

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title=f"Visit Completed: {doc.get('property_society') or doc.get('property_id')}",
        body=f"Completed by {current_user.get('full_name', 'Executive')}. Outcome: {payload.outcome or 'Completed'}.",
        notification_type="visit_completed",
        entity_type="visit",
        entity_id=doc["visit_id"],
    )

    return await visit_doc_to_response(db, updated_doc)


@router.post("/{visit_id}/reschedule", response_model=VisitResponse)
async def reschedule_visit(
    visit_id: str,
    payload: VisitReschedule,
    current_user: dict = Depends(get_current_user),
):
    """Reschedule visit date/time with mandatory reason."""
    db = get_database()
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")
    await _assert_visit_access(db, doc, current_user, action="reschedule")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This visit has already been {doc.get('status')}.")

    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    new_sched_utc = payload.new_scheduled_at.replace(tzinfo=timezone.utc) if payload.new_scheduled_at.tzinfo is None else payload.new_scheduled_at.astimezone(timezone.utc)
    if new_sched_utc < now - timedelta(minutes=2):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot reschedule a visit to a past date or time.",
        )

    await check_assignee_time_conflict(db, doc.get("assigned_to"), new_sched_utc, exclude_visit_id=doc["visit_id"])

    reason_label = f"[Did Not Happen] {payload.reason}" if getattr(payload, "did_not_happen", False) else payload.reason
    updated_doc = await db.visits.find_one_and_update(
        {"_id": doc["_id"], "status": {"$ne": "completed"}},
        {
            "$set": {
                "scheduled_at": new_sched_utc,
                "reschedule_reason": reason_label,
                "did_not_happen": bool(getattr(payload, "did_not_happen", False)),
                "status": "rescheduled",
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated_doc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Completed visits cannot be rescheduled.")

    await db.activity_events.insert_one({
        "event_type": "visit.rescheduled",
        "entity_type": "visit",
        "entity_id": doc["visit_id"],
        "actor_id": user_id_str,
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "new_scheduled_at": payload.new_scheduled_at.isoformat(),
            "reason": payload.reason,
        },
        "created_at": now,
    })

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin", "executive"],
        title=f"Visit Rescheduled: {doc.get('property_society') or doc.get('property_id')}",
        body=f"Visit #{doc['visit_id']} rescheduled. Reason: {payload.reason}",
        notification_type="visit_rescheduled",
        entity_type="visit",
        entity_id=doc["visit_id"],
    )

    return await visit_doc_to_response(db, updated_doc)


@router.post("/{visit_id}/cancel", response_model=VisitResponse)
async def cancel_visit(
    visit_id: str,
    payload: VisitCancel,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
    auth_data: dict = Depends(get_current_user_and_session),
):
    """Cancel visit with mandatory reason."""
    db = get_database()
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This visit has already been {doc.get('status')}.")

    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    if actor_role == "executive":
        await _assert_visit_access(db, doc, current_user, action="cancel")

    # Addendum Rule 3: Mandatory visit notes when Field Executive marks Visit Completed
    if actor_role == "field_executive" and not (payload.remarks and len(payload.remarks.strip()) >= 3):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please add visit notes (at least 3 characters) before completing the visit.",
        )

    updated_doc = await db.visits.find_one_and_update(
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

    await db.activity_events.insert_one({
        "event_type": "visit.cancelled",
        "entity_type": "visit",
        "entity_id": doc["visit_id"],
        "actor_id": user_id_str,
        "actor_role": current_user.get("role", "executive"),
        "details": {"reason": payload.reason},
        "created_at": now,
    })

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin", "executive"],
        title=f"Visit Cancelled: {doc.get('property_society') or doc.get('property_id')}",
        body=f"Visit #{doc['visit_id']} cancelled. Reason: {payload.reason}",
        notification_type="visit_cancelled",
        entity_type="visit",
        entity_id=doc["visit_id"],
    )

    return await visit_doc_to_response(db, updated_doc)


@router.post("/{visit_id}/reassign", response_model=VisitResponse)
async def reassign_visit(
    visit_id: str,
    payload: VisitReassign,
    current_user: dict = Depends(require_admin),
):
    """Admin / Super Admin reassigns visit to another executive."""
    db = get_database()
    now = datetime.now(timezone.utc)
    user_id_str = str(current_user["_id"])

    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This visit has already been {doc.get('status')}.")

    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    # Verify target executive exists
    target_user = await db.users.find_one({
        "$or": [
            {"_id": ObjectId(payload.new_assigned_to) if ObjectId.is_valid(payload.new_assigned_to) else None},
            {"email": payload.new_assigned_to},
        ]
    })
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Target executive '{payload.new_assigned_to}' not found.",
        )

    updated_doc = await db.visits.find_one_and_update(
        {"_id": doc["_id"]},
        {
            "$set": {
                "assigned_to": str(target_user["_id"]),
                "claim_status": "direct_assigned",
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    await db.activity_events.insert_one({
        "event_type": "visit.reassigned",
        "entity_type": "visit",
        "entity_id": doc["visit_id"],
        "actor_id": user_id_str,
        "actor_role": current_user.get("role", "admin"),
        "details": {"reassigned_to": str(target_user["_id"])},
        "created_at": now,
    })

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title=f"Visit Claimed: {updated_doc.get('property_society') or updated_doc.get('property_id')}",
        body=f"Claimed by {current_user.get('full_name', 'Executive')} for {updated_doc.get('customer_name')}.",
        notification_type="visit_claimed",
        entity_type="visit",
        entity_id=updated_doc["visit_id"],
    )

    return await visit_doc_to_response(db, updated_doc)


@router.post("/{visit_id}/close-deal", response_model=DealResponse)
async def close_deal_from_visit(
    visit_id: str,
    payload: dict = {},
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
    auth_data: dict = Depends(get_current_user_and_session),
):
    """
    PRD Section 5.15 & Phase 11:
    Initiate Deal Closed workflow directly from an active or completed visit.
    Automatically links visit's enquiry and property.
    """
    db = get_database()
    now = datetime.now(timezone.utc)

    visit = await get_visit_doc(db, visit_id)
    if not visit:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")

    # Addendum Rule 1: Upcoming visit cannot prematurely close into a deal
    sched_dt = ensure_utc(visit.get("scheduled_at"))
    if sched_dt and now < sched_dt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can start closing the deal only after the scheduled visit time.",
        )

    enquiry = await get_enquiry_doc(db, visit["enquiry_id"])
    if not enquiry:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Linked Enquiry '{visit['enquiry_id']}' not found.")

    prop = await db.properties.find_one({"property_id": visit["property_id"].upper()})
    if not prop:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Linked Property '{visit['property_id']}' not found.")

    trans_type = enquiry.get("transaction_type", "rent").lower()
    target_property_status = "rented" if trans_type == "rent" else "sold"

    # 1. Update property status
    await db.properties.update_one(
        {"property_id": prop["property_id"]},
        {
            "$set": {
                "status": target_property_status,
                "closed_deal_at": now,
                "closed_enquiry_id": enquiry["enquiry_id"],
                "updated_at": now,
                "updated_by": str(current_user["_id"]),
            }
        },
    )

    # 2. Generate Deal ID and store deal record
    deal_id = await generate_deal_id(db)
    deal_amount = float(payload.get("deal_amount") or prop.get("expected_amount", 0.0))
    exec_id = str(visit.get("assigned_to") or current_user["_id"])
    exec_name = current_user.get("full_name", "Staff Member")
    remarks = payload.get("final_remarks") or f"Deal closed directly from field visit #{visit['visit_id']}."

    deal_doc = {
        "deal_id": deal_id,
        "enquiry_id": enquiry["enquiry_id"],
        "customer_id": enquiry.get("customer_id"),
        "customer_name": enquiry.get("customer_name", "Customer"),
        "customer_phone": enquiry.get("customer_phone", ""),
        "property_id": prop["property_id"],
        "property_society": prop.get("society_name", ""),
        "property_location": prop.get("location", ""),
        "property_bhk": prop.get("bhk", ""),
        "transaction_type": trans_type,
        "deal_amount": deal_amount,
        "deal_date": now,
        "responsible_executive_id": exec_id,
        "responsible_executive_name": exec_name,
        "final_remarks": remarks,
        "created_at": now,
    }
    deal_res = await db.deals.insert_one(deal_doc)
    deal_doc["_id"] = deal_res.inserted_id

    # Final App: auto-update enquiry status to closing from visit deal action (Trial stays manual-only)
    if not (is_trial_context(auth_data.get("session")) or settings.APP_MODE == "trial"):
        await db.enquiries.update_one(
            {"enquiry_id": enquiry["enquiry_id"]},
            {"$set": {"status": "closing", "updated_at": now}},
        )
    # 4. Mark visit as completed with outcome
    await db.visits.update_one(
        {"_id": visit["_id"]},
        {
            "$set": {
                "status": "completed",
                "outcome": f"Deal Closed ({deal_id} • {prop['property_id']})",
                "remarks": remarks,
                "completed_at": now,
                "updated_at": now,
            }
        },
    )

    # 5. Broadcast notification & log activity
    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title="Field Visit Closed Deal! 🏆",
        body=f"Visit #{visit['visit_id']} converted! {enquiry.get('customer_name')} closed on {prop['property_id']} ({target_property_status.capitalize()}).",
        notification_type="deal_closed",
        entity_type="deal",
        entity_id=deal_id,
    )

    await db.activity_events.insert_one({
        "event_type": "deal.closed_from_visit",
        "entity_type": "deal",
        "entity_id": deal_id,
        "actor_id": str(current_user["_id"]),
        "actor_role": current_user.get("role", "executive"),
        "details": {
            "visit_id": visit["visit_id"],
            "property_id": prop["property_id"],
            "deal_amount": deal_amount,
            "property_status": target_property_status,
        },
        "created_at": now,
    })

    return DealResponse(
        id=str(deal_doc["_id"]),
        deal_id=deal_doc["deal_id"],
        enquiry_id=deal_doc["enquiry_id"],
        customer_id=deal_doc.get("customer_id"),
        customer_name=deal_doc["customer_name"],
        customer_phone=deal_doc.get("customer_phone"),
        property_id=deal_doc["property_id"],
        property_society=deal_doc.get("property_society"),
        property_location=deal_doc.get("property_location"),
        property_bhk=deal_doc.get("property_bhk"),
        transaction_type=deal_doc["transaction_type"],
        deal_amount=deal_doc["deal_amount"],
        deal_date=deal_doc["deal_date"],
        responsible_executive_id=deal_doc["responsible_executive_id"],
        responsible_executive_name=deal_doc["responsible_executive_name"],
        final_remarks=deal_doc.get("final_remarks"),
        created_at=deal_doc["created_at"],
    )


@router.post("/{visit_id}/abort-deal", response_model=VisitResponse)
async def abort_deal_from_visit(
    visit_id: str,
    payload: dict,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
    auth_data: dict = Depends(get_current_user_and_session),
):
    """
    PRD Section 5.15: Abort enquiry directly from visit.
    """
    db = get_database()
    now = datetime.now(timezone.utc)

    visit = await get_visit_doc(db, visit_id)
    if not visit:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")

    reason = payload.get("reason", "Client decided not to proceed after site visit.")
    remarks = payload.get("remarks")

    # Final App: auto-abort enquiry status from visit abort (Trial stays manual-only)
    if not (is_trial_context(auth_data.get("session")) or settings.APP_MODE == "trial"):
        await db.enquiries.update_one(
            {"enquiry_id": visit["enquiry_id"]},
            {"$set": {"status": "aborted", "abort_reason": reason, "updated_at": now}},
        )
    # Update visit
    updated_doc = await db.visits.find_one_and_update(
        {"_id": visit["_id"]},
        {
            "$set": {
                "status": "completed",
                "outcome": f"Enquiry Aborted: {reason}",
                "remarks": remarks or reason,
                "completed_at": now,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    await db.activity_events.insert_one({
        "event_type": "enquiry.aborted_from_visit",
        "entity_type": "enquiry",
        "entity_id": visit["enquiry_id"],
        "actor_id": str(current_user["_id"]),
        "actor_role": current_user.get("role", "executive"),
        "details": {"visit_id": visit["visit_id"], "reason": reason},
        "created_at": now,
    })

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title=f"Visit Claimed: {updated_doc.get('property_society') or updated_doc.get('property_id')}",
        body=f"Claimed by {current_user.get('full_name', 'Executive')} for {updated_doc.get('customer_name')}.",
        notification_type="visit_claimed",
        entity_type="visit",
        entity_id=updated_doc["visit_id"],
    )

    return await visit_doc_to_response(db, updated_doc)


@router.delete("/{visit_id}", status_code=status.HTTP_200_OK)
async def delete_visit(
    visit_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """Super Admin and Admin permanent deletion of a visit."""
    db = get_database()
    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Visit '{visit_id}' not found.",
        )

    await db.visits.delete_one({"visit_id": doc["visit_id"]})

    await log_activity(
        db=db,
        event_type="visit.deleted",
        entity_type="visit",
        entity_id=doc["visit_id"],
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={
            "deleted_visit_id": doc["visit_id"],
            "customer_name": doc.get("customer_name"),
            "property_id": doc.get("property_id"),
            "property_society": doc.get("property_society"),
            "enquiry_id": doc.get("enquiry_id"),
            "previous_status": doc.get("status"),
        },
    )

    return {"detail": f"Visit '{doc['visit_id']}' permanently deleted by Super Admin."}


@router.post("/{visit_id}/confirm", response_model=VisitResponse)
async def confirm_visit(
    visit_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Confirm a scheduled or rescheduled visit."""
    db = get_database()
    now = datetime.now(timezone.utc)
    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")
    if doc.get("status") in ("completed", "cancelled"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This visit has already been {doc.get('status')}.")

    updated_doc = await db.visits.find_one_and_update(
        {"_id": doc["_id"]},
        {"$set": {"status": "confirmed", "confirmed_at": now, "updated_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    await log_activity(
        db=db,
        event_type="visit.confirmed",
        entity_type="visit",
        entity_id=doc["visit_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=current_user.get("role", "executive"),
        details={"visit_id": doc["visit_id"], "enquiry_id": doc.get("enquiry_id"), "property_id": doc.get("property_id")},
    )
    return await visit_doc_to_response(db, updated_doc)


@router.get("/{visit_id}/timeline")
async def get_visit_timeline(
    visit_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Return full activity timeline for a specific visit."""
    db = get_database()
    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")

    await _assert_visit_access(db, doc, current_user, action="view")

    events = await db.activity_events.find(
        {"entity_type": "visit", "entity_id": doc["visit_id"]}
    ).sort("created_at", -1).to_list(length=100)

    items = []
    for ev in events:
        items.append({
            "id": str(ev["_id"]),
            "event_type": ev.get("event_type"),
            "actor_id": ev.get("actor_id"),
            "actor_name": ev.get("actor_name") or ev.get("actor_role", "User"),
            "actor_role": ev.get("actor_role"),
            "details": ev.get("details", {}),
            "created_at": ensure_utc(ev.get("created_at")),
        })
    return {"visit_id": doc["visit_id"], "items": items, "total": len(items)}


@router.patch("/{visit_id}/mobile-visibility", response_model=VisitResponse, summary="Admin toggles Customer/Owner mobile visibility for Field Staff")
async def update_visit_mobile_visibility(
    visit_id: str,
    payload: VisitMobileVisibilityUpdate,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    doc = await get_visit_doc(db, visit_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Visit '{visit_id}' not found.")

    now = datetime.now(timezone.utc)
    update_fields: dict = {"updated_at": now}
    if payload.allow_customer_mobile is not None:
        update_fields["allow_customer_mobile"] = bool(payload.allow_customer_mobile)
    if payload.allow_owner_mobile is not None:
        update_fields["allow_owner_mobile"] = bool(payload.allow_owner_mobile)
    if payload.allow_external_owner_mobile is not None:
        update_fields["allow_external_owner_mobile"] = bool(payload.allow_external_owner_mobile)

    await db.visits.update_one({"visit_id": doc["visit_id"]}, {"$set": update_fields})
    updated_doc = await db.visits.find_one({"visit_id": doc["visit_id"]})

    actor_name = current_user.get("full_name") or current_user.get("email") or "Admin"
    await log_activity(
        db=db,
        event_type="visit.mobile_visibility_updated",
        entity_type="visit",
        entity_id=doc["visit_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=current_user.get("role", "admin"),
        details={
            "allow_customer_mobile": updated_doc.get("allow_customer_mobile", False),
            "allow_owner_mobile": updated_doc.get("allow_owner_mobile", False),
            "message": f"Mobile visibility updated by {actor_name} (Customer: {updated_doc.get('allow_customer_mobile', False)}, Owner: {updated_doc.get('allow_owner_mobile', False)})",
        },
    )
    return await visit_doc_to_response(db, updated_doc)

