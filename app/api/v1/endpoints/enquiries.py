import math
import re
from datetime import datetime, timezone
from typing import Optional
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.app.core.deps import get_current_user, require_roles, require_trial_blocked
from backend.app.core.database import get_database
from backend.app.core.datetime_utils import ensure_utc
from backend.app.schemas.enquiry import (
    EnquiryCreate,
    EnquiryUpdate,
    EnquiryStatusChange,
    EnquiryResponse,
    EnquiryListResponse,
)
from backend.app.schemas.deal import DealCloseRequest, EnquiryAbortRequest, DealResponse
from backend.app.services.property_service import normalize_phone, log_activity
from backend.app.services.sequence_service import generate_enquiry_id, generate_deal_id
from backend.app.services.notification_service import create_in_app_notification, broadcast_notification


router = APIRouter()


async def get_enquiry_doc(db, identifier: str) -> Optional[dict]:
    clean = str(identifier).strip()
    query_list = [
        {"enquiry_id": clean},
        {"enquiry_id": clean.upper()},
        {"enquiry_id": {"$regex": f"^{re.escape(clean)}$", "$options": "i"}},
    ]
    if ObjectId.is_valid(clean):
        query_list.append({"_id": ObjectId(clean)})
    return await db.enquiries.find_one({"$or": query_list})


def enquiry_doc_to_response(doc: dict) -> EnquiryResponse:
    return EnquiryResponse(
        id=str(doc["_id"]),
        enquiry_id=doc["enquiry_id"],
        customer_id=doc.get("customer_id"),
        customer_name=doc.get("customer_name", "Unknown"),
        customer_phone=doc.get("customer_phone", ""),
        customer_phone_normalized=doc.get("customer_phone_normalized", ""),
        alternate_phone=doc.get("alternate_phone"),
        whatsapp_phone=doc.get("whatsapp_phone"),
        customer_type=doc.get("customer_type", "tenant"),
        transaction_type=doc.get("transaction_type", "rent"),
        looking_for=doc.get("looking_for", ""),
        configurations=doc.get("configurations") or ([s.strip() for s in str(doc.get("looking_for", "")).split(",") if s.strip()] if doc.get("looking_for") else []),
        preferred_locations=doc.get("preferred_locations", []),
        preferred_societies=doc.get("preferred_societies", []),
        budget_min=float(doc.get("budget_min", 0.0)),
        budget_max=float(doc.get("budget_max", 0.0)),
        maintenance_preference=doc.get("maintenance_preference", "included"),
        tenant_type=doc.get("tenant_type", "Family"),
        furnishing=doc.get("furnishing"),
        furnishing_preferences=doc.get("furnishing_preferences") or ([s.strip() for s in str(doc.get("furnishing", "")).split(",") if s.strip()] if doc.get("furnishing") else []),
        move_in_date=doc.get("move_in_date"),
        move_in_by=doc.get("move_in_by") or doc.get("move_in_date"),
        has_active_meeting=bool(doc.get("has_active_meeting", False)),
        active_meeting_count=int(doc.get("active_meeting_count", 0)),
        priority=doc.get("priority", "urgent"),
        lead_source=doc.get("lead_source"),
        lead_source_other=doc.get("lead_source_other"),
        status=doc.get("status", "new"),
        abort_reason=doc.get("abort_reason"),
        responsible_employee_id=doc.get("responsible_employee_id"),
        responsible_employee_name=doc.get("responsible_employee_name"),
        claimed_by=str(doc["claimed_by"]) if doc.get("claimed_by") else None,
        claimed_by_name=doc.get("claimed_by_name"),
        claimed_at=ensure_utc(doc.get("claimed_at")),
        is_locked=bool(doc.get("is_locked", False)),
        reassigned_at=ensure_utc(doc.get("reassigned_at")),
        reassigned_from_name=doc.get("reassigned_from_name"),
        notes=doc.get("notes"),
        allow_customer_mobile=bool(doc.get("allow_customer_mobile", True)),
        deal_closure_checklist=doc.get("deal_closure_checklist"),
        last_followup_at=ensure_utc(doc.get("last_followup_at")),
        next_followup_at=ensure_utc(doc.get("next_followup_at")),
        created_by=str(doc.get("created_by", "")),
        created_by_name=doc.get("created_by_name"),
        updated_by=str(doc.get("updated_by", "")) if doc.get("updated_by") else None,
        created_at=ensure_utc(doc.get("created_at")) or datetime.now(timezone.utc),
        updated_at=ensure_utc(doc.get("updated_at")) or datetime.now(timezone.utc),
        archived_at=ensure_utc(doc.get("archived_at")),
        restored_at=ensure_utc(doc.get("restored_at")),
    )


@router.get("/check-phone")
async def check_enquiry_phone(
    phone: str = Query(..., min_length=4, description="Phone number to check for existing enquiries"),
    current_user: dict = Depends(get_current_user),
):
    """Non-blocking repeat-client lookup across standalone enquiries."""
    db = get_database()
    normalized = normalize_phone(phone)
    if not normalized or len(normalized) < 4:
        return {"has_existing": False, "active_count": 0, "total_count": 0, "matches": []}

    cursor = db.enquiries.find({
        "$or": [
            {"customer_phone_normalized": normalized},
            {"alternate_phone_normalized": normalized},
            {"whatsapp_phone_normalized": normalized},
        ]
    }).sort("created_at", -1).limit(20)
    docs = await cursor.to_list(length=20)
    closed_st = {"deal_closed", "aborted", "not_interested", "fulfilled", "closing"}
    matches = []
    active_count = 0
    for d in docs:
        st = str(d.get("status") or "new").lower()
        is_active = st not in closed_st
        if is_active:
            active_count += 1
        matches.append({
            "enquiry_id": d["enquiry_id"],
            "customer_name": d.get("customer_name", "Unknown"),
            "looking_for": d.get("looking_for", ""),
            "transaction_type": d.get("transaction_type", "rent"),
            "status": st,
            "is_active": is_active,
        })
    return {
        "has_existing": len(matches) > 0,
        "active_count": active_count,
        "total_count": len(matches),
        "matches": matches,
    }


@router.get("", response_model=EnquiryListResponse)
async def list_enquiries(
    search: Optional[str] = Query(None, description="Search by customer name, phone, enquiry ID, or requirement"),
    customer_id: Optional[str] = None,
    transaction_type: Optional[str] = Query(None, pattern="^(rent|sale)$"),
    looking_for: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    min_budget: Optional[float] = Query(None, ge=0),
    max_budget: Optional[float] = Query(None, ge=0),
    claim_filter: Optional[str] = Query(None, description="unclaimed | mine | all"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    active_only: Optional[bool] = Query(None, description="Filter only active enquiries"),
    current_user: dict = Depends(get_current_user),
):
    """Query and filter customer enquiries with role-based visibility and claim filtering."""
    db = get_database()
    role = (current_user.get("role") or "executive").lower()
    user_id_str = str(current_user["_id"])

    if role == "field_executive":
        return EnquiryListResponse(items=[], total=0, page=page, limit=limit, pages=0)

    query: dict = {}

    if role == "executive":
        if claim_filter == "unclaimed":
            query["$and"] = [
                {"$or": [{"claimed_by": None}, {"claimed_by": {"$exists": False}}]},
                {"$or": [{"responsible_employee_id": None}, {"responsible_employee_id": {"$exists": False}}]},
            ]
        elif claim_filter == "mine":
            query["$or"] = [{"claimed_by": user_id_str}, {"responsible_employee_id": user_id_str}]
        else:
            query["$or"] = [
                {"claimed_by": user_id_str},
                {"responsible_employee_id": user_id_str},
                {"assigned_to": user_id_str},
                {
                    "$and": [
                        {"$or": [{"claimed_by": None}, {"claimed_by": {"$exists": False}}]},
                        {"$or": [{"responsible_employee_id": None}, {"responsible_employee_id": {"$exists": False}}]},
                        {"status": {"$nin": ["closing", "closing_initiated", "deal_closed", "fulfilled", "aborted", "not_interested", "cancelled", "lost", "archived"]}},
                    ]
                },
            ]
    elif claim_filter == "unclaimed":
        query["$and"] = [
            {"$or": [{"claimed_by": None}, {"claimed_by": {"$exists": False}}]},
            {"$or": [{"responsible_employee_id": None}, {"responsible_employee_id": {"$exists": False}}]},
        ]
    elif claim_filter == "mine":
        query["$or"] = [{"claimed_by": user_id_str}, {"responsible_employee_id": user_id_str}]

    if customer_id:
        query["customer_id"] = customer_id
    if transaction_type:
        tt_vals = [t.strip().lower() for t in transaction_type.split(",") if t.strip()]
        query["transaction_type"] = {"$in": tt_vals} if len(tt_vals) > 1 else tt_vals[0]
    if looking_for:
        lf_vals = [v.strip() for v in looking_for.split(",") if v.strip()]
        if len(lf_vals) == 1:
            escaped_lf = re.escape(lf_vals[0])
            query.setdefault("$and", []).append({
                "$or": [
                    {"looking_for": {"$regex": escaped_lf, "$options": "i"}},
                    {"configurations": {"$in": [lf_vals[0]]}},
                ]
            })
        elif len(lf_vals) > 1:
            lf_ors = []
            for v in lf_vals:
                lf_ors.append({"looking_for": {"$regex": re.escape(v), "$options": "i"}})
                lf_ors.append({"configurations": {"$in": [v]}})
            query.setdefault("$and", []).append({"$or": lf_ors})
    if status:
        st_vals = [s.strip() for s in status.split(",") if s.strip()]
        query["status"] = {"$in": st_vals} if len(st_vals) > 1 else st_vals[0]
    elif active_only:
        query["status"] = {"$nin": ["closing", "closing_initiated", "fulfilled", "deal_closed", "aborted", "cancelled", "lost", "archived"]}
    if priority:
        pr_vals = [p.strip().lower() for p in priority.split(",") if p.strip()]
        query["priority"] = {"$in": pr_vals} if len(pr_vals) > 1 else pr_vals[0]

    if min_budget is not None or max_budget is not None:
        if min_budget is not None and max_budget is not None:
            query["budget_min"] = {"$lte": max_budget}
            query["budget_max"] = {"$gte": min_budget}
        elif min_budget is not None:
            query["budget_max"] = {"$gte": min_budget}
        elif max_budget is not None:
            query["budget_min"] = {"$lte": max_budget}

    if search and search.strip():
        term = search.strip()
        escaped = re.escape(term)
        normalized_num = normalize_phone(term)
        or_clauses = [
            {"enquiry_id": {"$regex": escaped, "$options": "i"}},
            {"customer_name": {"$regex": escaped, "$options": "i"}},
            {"looking_for": {"$regex": escaped, "$options": "i"}},
            {"preferred_locations": {"$regex": escaped, "$options": "i"}},
        ]
        if normalized_num:
            or_clauses.append({"customer_phone_normalized": {"$regex": normalized_num}})
        query["$or"] = or_clauses

    skip = (page - 1) * limit
    total = await db.enquiries.count_documents(query)
    cursor = db.enquiries.find(query).sort([("created_at", -1)]).skip(skip).limit(limit)
    items_docs = await cursor.to_list(length=limit)

    # Recompute live active meeting counts so deleted/cancelled meetings never leave stale indicators
    enq_ids = [d["enquiry_id"] for d in items_docs if d.get("enquiry_id")]
    if enq_ids:
        active_meetings = await db.meetings.find({
            "enquiry_id": {"$in": enq_ids},
            "status": {"$in": ["scheduled", "confirmed", "rescheduled", "meeting_followup"]},
        }).to_list(length=500)
        m_counts: dict = {}
        for m in active_meetings:
            eid = m.get("enquiry_id")
            if eid:
                m_counts[eid] = m_counts.get(eid, 0) + 1
        for d in items_docs:
            cnt = m_counts.get(d.get("enquiry_id"), 0)
            d["active_meeting_count"] = cnt
            d["has_active_meeting"] = cnt > 0
            if cnt == 0 and d.get("status") == "meeting_scheduled":
                d["status"] = "follow_up"
                await db.enquiries.update_one(
                    {"enquiry_id": d["enquiry_id"], "status": "meeting_scheduled"},
                    {"$set": {"status": "follow_up", "has_active_meeting": False, "active_meeting_count": 0}},
                )

    return EnquiryListResponse(
        items=[enquiry_doc_to_response(d) for d in items_docs],
        total=total,
        page=page,
        limit=limit,
        pages=math.ceil(total / limit) if total > 0 else 0,
    )


@router.post("", response_model=EnquiryResponse, status_code=status.HTTP_201_CREATED)
async def create_enquiry(
    enq_in: EnquiryCreate,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """
    Create a standalone Enquiry (single query per client requirement).
    Optionally resolves legacy customer_id if provided, or uses direct contact fields.
    """
    db = get_database()
    customer = None
    if enq_in.customer_id and str(enq_in.customer_id).strip():
        clean_cid = str(enq_in.customer_id).strip()
        cust_query_list = [
            {"customer_id": clean_cid},
            {"customer_id": clean_cid.upper()},
            {"customer_id": {"$regex": f"^{re.escape(clean_cid)}$", "$options": "i"}},
        ]
        if ObjectId.is_valid(clean_cid):
            cust_query_list.append({"_id": ObjectId(clean_cid)})
        customer = await db.customers.find_one({"$or": cust_query_list})
        if not customer:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Customer with ID '{enq_in.customer_id}' does not exist.",
            )

    resolved_name = (enq_in.customer_name or (customer or {}).get("name") or "").strip()
    resolved_phone = (enq_in.customer_phone or (customer or {}).get("primary_phone") or "").strip()
    if not resolved_name or not resolved_phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Client name and phone number are required.",
        )

    resolved_looking_for = (
        (enq_in.looking_for or "").strip()
        or ", ".join([str(c).strip() for c in (enq_in.configurations or []) if str(c).strip()])
    )
    if not resolved_looking_for:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please select or enter at least one property configuration (e.g. 2 BHK).",
        )

    resolved_alt = (enq_in.alternate_phone or (customer or {}).get("alternate_phone") or "").strip() or None
    resolved_wa = (enq_in.whatsapp_phone or (customer or {}).get("whatsapp_phone") or "").strip() or None
    resolved_type = enq_in.customer_type or (customer or {}).get("customer_type") or "tenant"
    resolved_lead_source = enq_in.lead_source or (customer or {}).get("lead_source")
    resolved_lead_source_other = enq_in.lead_source_other or (customer or {}).get("lead_source_other")

    enquiry_id = await generate_enquiry_id(db)
    now = datetime.now(timezone.utc)

    doc = enq_in.model_dump()
    doc["enquiry_id"] = enquiry_id
    doc["looking_for"] = resolved_looking_for
    doc["configurations"] = enq_in.configurations or [s.strip() for s in resolved_looking_for.split(",") if s.strip()]
    doc["customer_id"] = (customer.get("customer_id") or str(customer["_id"])) if customer else None
    doc["customer_name"] = resolved_name
    doc["customer_phone"] = resolved_phone
    doc["customer_phone_normalized"] = normalize_phone(resolved_phone)
    doc["alternate_phone"] = resolved_alt
    doc["alternate_phone_normalized"] = normalize_phone(resolved_alt) if resolved_alt else None
    doc["whatsapp_phone"] = resolved_wa
    doc["whatsapp_phone_normalized"] = normalize_phone(resolved_wa) if resolved_wa else None
    doc["customer_type"] = resolved_type
    doc["lead_source"] = resolved_lead_source
    doc["lead_source_other"] = resolved_lead_source_other
    doc["created_by"] = str(current_user["_id"])
    doc["created_by_name"] = current_user.get("full_name", "")
    doc["created_at"] = now
    doc["updated_at"] = now

    if doc.get("responsible_employee_id"):
        emp = await db.users.find_one({"_id": ObjectId(doc["responsible_employee_id"])}) if ObjectId.is_valid(str(doc["responsible_employee_id"])) else None
        doc["responsible_employee_name"] = (emp or {}).get("full_name")
        doc["claimed_by"] = str(doc["responsible_employee_id"])
        doc["claimed_by_name"] = (emp or {}).get("full_name")
        doc["claimed_at"] = now
        doc["is_locked"] = True
    else:
        doc["claimed_by"] = None
        doc["claimed_by_name"] = None
        doc["claimed_at"] = None
        doc["is_locked"] = False

    result = await db.enquiries.insert_one(doc)
    doc["_id"] = result.inserted_id

    for loc in (enq_in.preferred_locations or []):
        clean_loc = (loc or "").strip()
        if clean_loc and clean_loc.lower() not in ("other", "n/a", "na", "none"):
            exists_loc = await db.master_data.find_one({
                "category": "location",
                "value": {"$regex": f"^{re.escape(clean_loc)}$", "$options": "i"},
            })
            if not exists_loc:
                await db.master_data.insert_one({
                    "category": "location",
                    "label": clean_loc,
                    "value": clean_loc,
                    "is_active": True,
                    "created_by": str(current_user["_id"]),
                    "created_at": now,
                    "updated_at": now,
                })
    if enq_in.lead_source_other and doc.get("customer_id"):
        await db.customers.update_one(
            {"customer_id": doc["customer_id"]},
            {"$set": {"lead_source_other": enq_in.lead_source_other, "updated_at": now}},
        )

    if not doc.get("is_locked"):
        await broadcast_notification(
            db=db,
            target_roles=["executive"],
            title=f"New Open Pool Lead: {resolved_name}",
            body=f"Looking for {enq_in.looking_for} ({enq_in.transaction_type.upper()}). Tap to claim this lead!",
            notification_type="lead_unclaimed",
            entity_type="enquiry",
            entity_id=enquiry_id,
        )
    elif doc.get("responsible_employee_id") and str(doc["responsible_employee_id"]) != str(current_user["_id"]):
        await create_in_app_notification(
            db=db,
            user_id=str(doc["responsible_employee_id"]),
            title=f"New Lead Assigned: {resolved_name}",
            body=f"Assigned by {current_user.get('full_name', 'Admin')}: {enq_in.looking_for} ({enq_in.transaction_type.upper()})",
            notification_type="lead_assigned",
            entity_type="enquiry",
            entity_id=enquiry_id,
        )
    doc["_id"] = result.inserted_id

    # Broadcast notification to admins only (executives get targeted or open-pool notifications above)
    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title=f"New Enquiry: {resolved_name} • {enq_in.looking_for}",
        body=f"Budget: ₹{enq_in.budget_min:,.0f} - ₹{enq_in.budget_max:,.0f} | Loc: {', '.join(enq_in.preferred_locations[:2]) if enq_in.preferred_locations else 'Any'}",
        notification_type="lead_assigned",
        entity_type="enquiry",
        entity_id=enquiry_id,
    )

    await log_activity(
        db=db,
        event_type="enquiry.created",
        entity_type="enquiry",
        entity_id=enquiry_id,
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={
            "customer_id": doc.get("customer_id"),
            "customer_name": resolved_name,
            "looking_for": enq_in.looking_for,
            "budget": f"{enq_in.budget_min}-{enq_in.budget_max}",
            "status": enq_in.status,
        },
    )

    return enquiry_doc_to_response(doc)


def _can_executive_access_enquiry(doc: dict, user_id_str: str) -> bool:
    claimed_by = str(doc.get("claimed_by") or "")
    assigned_to = str(doc.get("assigned_to") or "")
    resp_emp = str(doc.get("responsible_employee_id") or "")
    closed_by = str(doc.get("closed_by") or "")
    st = str(doc.get("status") or "").lower()
    if st in ("closing", "closing_initiated", "deal_closed", "fulfilled", "aborted", "not_interested", "cancelled", "lost", "archived"):
        return user_id_str in (claimed_by, assigned_to, resp_emp, closed_by)
    if not claimed_by and not assigned_to and not resp_emp:
        return True
    return user_id_str in (claimed_by, assigned_to, resp_emp)


@router.get("/{enquiry_id}", response_model=EnquiryResponse)
async def get_enquiry(
    enquiry_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Retrieve details of a single enquiry record."""
    db = get_database()
    role = (current_user.get("role") or "executive").lower()
    if role == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot access enquiry details.")
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")
    if role == "executive" and not _can_executive_access_enquiry(doc, str(current_user["_id"])):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This enquiry is assigned to another executive.")
    active_m_cnt = await db.meetings.count_documents({
        "enquiry_id": doc["enquiry_id"],
        "status": {"$in": ["scheduled", "confirmed", "rescheduled", "meeting_followup"]},
    })
    doc["active_meeting_count"] = active_m_cnt
    doc["has_active_meeting"] = active_m_cnt > 0
    if active_m_cnt == 0 and doc.get("status") == "meeting_scheduled":
        doc["status"] = "follow_up"
    return enquiry_doc_to_response(doc)


@router.post("/{enquiry_id}/claim", response_model=EnquiryResponse, summary="Claim an unclaimed enquiry and lock it to the user")
async def claim_enquiry(
    enquiry_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    db = get_database()
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")

    user_id_str = str(current_user["_id"])
    if doc.get("is_locked") and doc.get("claimed_by") and str(doc["claimed_by"]) != user_id_str:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Lead already claimed & locked by {doc.get('claimed_by_name') or 'another executive'}.",
        )

    now = datetime.now(timezone.utc)
    claimer_name = current_user.get("full_name", "")
    claim_update: dict = {
        "claimed_by": user_id_str,
        "claimed_by_name": claimer_name,
        "claimed_at": now,
        "responsible_employee_id": user_id_str,
        "responsible_employee_name": claimer_name,
        "is_locked": True,
        "updated_at": now,
        "updated_by": user_id_str,
    }
    if str(doc.get("status") or "new").lower() == "new":
        claim_update["status"] = "contacted"
    await db.enquiries.update_one(
        {"enquiry_id": doc["enquiry_id"]},
        {"$set": claim_update},
    )
    updated = await db.enquiries.find_one({"enquiry_id": doc["enquiry_id"]})

    await log_activity(
        db=db,
        event_type="enquiry.claimed",
        entity_type="enquiry",
        entity_id=doc["enquiry_id"],
        actor_id=user_id_str,
        actor_name=claimer_name,
        actor_role=current_user.get("role", ""),
        details={"customer_name": doc.get("customer_name"), "locked_to": claimer_name},
    )
    return enquiry_doc_to_response(updated)


@router.post("/{enquiry_id}/reassign", response_model=EnquiryResponse, summary="Admin/Super Admin reassigns or unlocks a lead")
async def reassign_enquiry(
    enquiry_id: str,
    payload: dict = {},
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")

    new_user_id = payload.get("executive_id") or payload.get("assigned_to")
    now = datetime.now(timezone.utc)
    prev_name = doc.get("claimed_by_name") or doc.get("responsible_employee_name") or "Open Pool"

    if not new_user_id:
        # Unlock back to unclaimed open pool
        await db.enquiries.update_one(
            {"enquiry_id": doc["enquiry_id"]},
            {
                "$set": {
                    "claimed_by": None,
                    "claimed_by_name": None,
                    "claimed_at": None,
                    "responsible_employee_id": None,
                    "responsible_employee_name": None,
                    "is_locked": False,
                    "reassigned_at": now,
                    "reassigned_from_name": prev_name,
                    "updated_at": now,
                    "updated_by": str(current_user["_id"]),
                }
            },
        )
        new_name = "Open Pool"
    else:
        target = await db.users.find_one({"_id": ObjectId(new_user_id)}) if ObjectId.is_valid(str(new_user_id)) else None
        if not target:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target executive not found.")
        new_name = target.get("full_name", "")
        await db.enquiries.update_one(
            {"enquiry_id": doc["enquiry_id"]},
            {
                "$set": {
                    "claimed_by": str(target["_id"]),
                    "claimed_by_name": new_name,
                    "claimed_at": now,
                    "responsible_employee_id": str(target["_id"]),
                    "responsible_employee_name": new_name,
                    "is_locked": True,
                    "reassigned_at": now,
                    "reassigned_from_name": prev_name,
                    "updated_at": now,
                    "updated_by": str(current_user["_id"]),
                }
            },
        )
        await create_in_app_notification(
            db=db,
            user_id=str(target["_id"]),
            title=f"Lead Reassigned: {doc.get('customer_name')}",
            body=f"Reassigned to you by {current_user.get('full_name', 'Admin')}. Previous follow-ups are visible.",
            notification_type="lead_reassigned",
            entity_type="enquiry",
            entity_id=doc["enquiry_id"],
        )

    updated = await db.enquiries.find_one({"enquiry_id": doc["enquiry_id"]})
    await log_activity(
        db=db,
        event_type="enquiry.reassigned",
        entity_type="enquiry",
        entity_id=doc["enquiry_id"],
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={"from": prev_name, "to": new_name, "customer_name": doc.get("customer_name")},
    )
    return enquiry_doc_to_response(updated)


@router.patch("/{enquiry_id}", response_model=EnquiryResponse)
async def update_enquiry(
    enquiry_id: str,
    enq_update: EnquiryUpdate,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """Update mutable enquiry fields."""
    db = get_database()
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")

    update_fields = enq_update.model_dump(exclude_unset=True)
    if not update_fields:
        return enquiry_doc_to_response(doc)

    now = datetime.now(timezone.utc)
    if "customer_phone" in update_fields and update_fields["customer_phone"]:
        update_fields["customer_phone_normalized"] = normalize_phone(update_fields["customer_phone"])
    if "alternate_phone" in update_fields:
        update_fields["alternate_phone_normalized"] = normalize_phone(update_fields["alternate_phone"]) if update_fields["alternate_phone"] else None
    if "whatsapp_phone" in update_fields:
        update_fields["whatsapp_phone_normalized"] = normalize_phone(update_fields["whatsapp_phone"]) if update_fields["whatsapp_phone"] else None
    update_fields["updated_at"] = now
    update_fields["updated_by"] = str(current_user["_id"])

    await db.enquiries.update_one({"enquiry_id": doc["enquiry_id"]}, {"$set": update_fields})
    if doc.get("customer_id") and any(k in update_fields for k in ("lead_source", "lead_source_other", "customer_phone", "customer_name")):
        cust_sync: dict = {"updated_at": now}
        if "lead_source" in update_fields:
            cust_sync["lead_source"] = update_fields["lead_source"]
        if "lead_source_other" in update_fields and update_fields["lead_source_other"] is not None:
            cust_sync["lead_source_other"] = update_fields["lead_source_other"]
        if "customer_phone" in update_fields and update_fields["customer_phone"]:
            cust_sync["primary_phone"] = update_fields["customer_phone"]
            cust_sync["primary_phone_normalized"] = update_fields["customer_phone_normalized"]
        if "customer_name" in update_fields and update_fields["customer_name"]:
            cust_sync["name"] = update_fields["customer_name"]
        await db.customers.update_one({"customer_id": doc["customer_id"]}, {"$set": cust_sync})
    updated = await db.enquiries.find_one({"enquiry_id": doc["enquiry_id"]})

    for loc in (update_fields.get("preferred_locations") or []):
        clean_loc = (loc or "").strip()
        if clean_loc and clean_loc.lower() not in ("other", "n/a", "na", "none"):
            exists_loc = await db.master_data.find_one({
                "category": "location",
                "value": {"$regex": f"^{re.escape(clean_loc)}$", "$options": "i"},
            })
            if not exists_loc:
                await db.master_data.insert_one({
                    "category": "location",
                    "label": clean_loc,
                    "value": clean_loc,
                    "is_active": True,
                    "created_by": str(current_user["_id"]),
                    "created_at": now,
                    "updated_at": now,
                })

    changed_summary = {}
    for k, new_val in update_fields.items():
        if k not in ("updated_at", "updated_by"):
            old_val = doc.get(k)
            if old_val != new_val:
                changed_summary[k] = {"from": str(old_val) if old_val is not None else None, "to": str(new_val) if new_val is not None else None}

    if "deal_closure_checklist" in update_fields and isinstance(update_fields["deal_closure_checklist"], dict):
        chk = update_fields["deal_closure_checklist"]
        done_labels = []
        pending_labels = []
        checks = [
            ("aadhaar_owner", "Owner Aadhaar"),
            ("photo_owner", "Owner Photo"),
            ("aadhaar_tenant", "Tenant Aadhaar"),
            ("photo_tenant_family", "Tenant & Family Photo"),
            ("aadhaar_tenant_family", "Tenant Family Aadhaar"),
            ("working_id_tenant", "Tenant Working ID"),
        ]
        for k_chk, lbl in checks:
            if chk.get(k_chk):
                done_labels.append(lbl)
            else:
                pending_labels.append(lbl)
        if chk.get("police_verification") == "Yes":
            done_labels.append("Police Verification (Yes)")
        else:
            pending_labels.append("Police Verification (No)")
        if chk.get("rent_agreement") == "Signed":
            done_labels.append("Rent Agreement (Signed)")
        else:
            pending_labels.append("Rent Agreement (Not Signed)")
        if chk.get("is_broker"):
            if chk.get("aadhaar_broker"):
                done_labels.append("Broker Aadhaar")
            else:
                pending_labels.append("Broker Aadhaar")

        party_parts = []
        if chk.get("owner_name") or chk.get("owner_phone"):
            owner_alt = f", Alt: {chk.get('owner_alt_phone')}" if chk.get("owner_alt_phone") else ""
            party_parts.append(f"Owner: {chk.get('owner_name') or '—'} ({chk.get('owner_phone') or '—'}{owner_alt})")
        if chk.get("tenant_name") or chk.get("tenant_phone"):
            tenant_alt = f", Alt: {chk.get('tenant_alt_phone')}" if chk.get("tenant_alt_phone") else ""
            party_parts.append(f"Tenant: {chk.get('tenant_name') or '—'} ({chk.get('tenant_phone') or '—'}{tenant_alt})")
        if chk.get("is_broker") and (chk.get("broker_name") or chk.get("broker_phone")):
            party_parts.append(f"Broker: {chk.get('broker_name') or '—'} ({chk.get('broker_phone') or '—'})")

        status_text = "All documents verified (Deal Closed Green)" if not pending_labels else f"Pending: {', '.join(pending_labels)}"
        msg_parts = [status_text]
        if done_labels:
            msg_parts.append(f"Completed: {', '.join(done_labels)}")
        if party_parts:
            msg_parts.append(" | ".join(party_parts))

        await log_activity(
            db=db,
            event_type="enquiry.deal_checklist_updated",
            entity_type="enquiry",
            entity_id=doc["enquiry_id"],
            actor_id=str(current_user["_id"]),
            actor_name=current_user.get("full_name", ""),
            actor_role=current_user.get("role", ""),
            details={
                "message": " • ".join(msg_parts),
                "completed": done_labels,
                "pending": pending_labels,
                "finalized": len(pending_labels) == 0,
            },
        )
    else:
        await log_activity(
            db=db,
            event_type="enquiry.updated",
            entity_type="enquiry",
            entity_id=doc["enquiry_id"],
            actor_id=str(current_user["_id"]),
            actor_name=current_user.get("full_name", ""),
            actor_role=current_user.get("role", ""),
            details={"updated_fields": list(changed_summary.keys()) or list(update_fields.keys()), "changes": changed_summary},
        )

    return enquiry_doc_to_response(updated)


@router.post("/{enquiry_id}/status", response_model=EnquiryResponse)
async def change_enquiry_status(
    enquiry_id: str,
    status_in: EnquiryStatusChange,
    current_user: dict = Depends(get_current_user),
):
    """Change enquiry status (e.g. to deal_closed, aborted with reason, etc.)."""
    db = get_database()
    role = (current_user.get("role") or "executive").lower()
    if role == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot modify enquiry status.")
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")
    if role == "executive" and not _can_executive_access_enquiry(doc, str(current_user["_id"])):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This enquiry is assigned to another executive.")

    now = datetime.now(timezone.utc)
    update_doc: dict = {
        "status": status_in.status,
        "updated_at": now,
        "updated_by": str(current_user["_id"]),
    }
    if status_in.status == "aborted":
        update_doc["abort_reason"] = status_in.reason or "No reason specified"
    if status_in.status in ("not_interested", "aborted"):
        update_doc["customer_id"] = None
    if status_in.status == "new" and str(doc.get("status") or "").lower() in ("aborted", "not_interested", "cancelled", "archived", "lost"):
        update_doc["abort_reason"] = None
        update_doc["archived_at"] = None
        update_doc["restored_at"] = now
    if status_in.notes:
        update_doc["notes"] = f"{doc.get('notes', '')}\n[{status_in.status.upper()}]: {status_in.notes}".strip()

    await db.enquiries.update_one({"enquiry_id": doc["enquiry_id"]}, {"$set": update_doc})
    if status_in.status in ("not_interested", "aborted") and doc.get("customer_id"):
        await log_activity(
            db=db,
            event_type="customer_id.removed",
            entity_type="enquiry",
            entity_id=doc["enquiry_id"],
            actor_id=str(current_user["_id"]),
            actor_name=current_user.get("full_name") or current_user.get("email") or "Staff",
            actor_role=current_user.get("role", ""),
            details={"removed_customer_id": doc.get("customer_id"), "reason": status_in.status, "message": f"Customer ID {doc.get('customer_id')} removed ({status_in.status})"},
        )
    updated = await db.enquiries.find_one({"enquiry_id": doc["enquiry_id"]})

    await log_activity(
        db=db,
        event_type="enquiry.status_changed",
        entity_type="enquiry",
        entity_id=doc["enquiry_id"],
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={"old_status": doc.get("status"), "new_status": status_in.status, "reason": status_in.reason},
    )

    return enquiry_doc_to_response(updated)


@router.post("/{enquiry_id}/close-deal", response_model=DealResponse, dependencies=[Depends(require_trial_blocked("Deal Closing"))])
async def close_enquiry_deal(
    enquiry_id: str,
    payload: DealCloseRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    PRD Section 5.15 & Phase 11: Deal Close Lifecycle.
    - Sets enquiry status to deal_closed.
    - Automatically updates property status to Rented (for rent) or Sold (for sale).
    - Persists an immutable deal record in the 'deals' collection.
    - If initiated from a visit, updates linked visit outcome.
    - Broadcasts notification and writes audit log.
    """
    db = get_database()
    now = datetime.now(timezone.utc)

    enquiry = await get_enquiry_doc(db, enquiry_id)
    if not enquiry:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")

    if enquiry.get("status") in ("deal_closed", "closing", "closing_initiated"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Enquiry is already in closing or closed.")

    # 1. Look up property (or allow OTHER for broker_outer)
    prop_id_clean = payload.property_id.strip().upper()
    is_other_prop = prop_id_clean == "OTHER"
    prop = None
    if not is_other_prop:
        prop = await db.properties.find_one({"property_id": prop_id_clean})
        if not prop:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Property '{prop_id_clean}' does not exist in inventory.",
            )
        prop_st = str(prop.get("status") or "").lower()
        if prop_st in ("rented", "sold", "archived", "unavailable"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Property '{prop_id_clean}' is already {prop_st} and cannot be reserved for a new deal.",
            )
        if prop_st == "reserved" and prop.get("closed_enquiry_id") not in (None, "", enquiry["enquiry_id"]):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Property '{prop_id_clean}' is already reserved for another closing deal.",
            )

    # 2. Reserve property while deal is in 'closing' stage (becomes rented/sold on finalize)
    trans_type = enquiry.get("transaction_type", "rent").lower()

    # 3. Update property status atomically to 'reserved' during Closing (if real inventory property)
    if prop:
        await db.properties.update_one(
            {"property_id": prop["property_id"]},
            {
                "$set": {
                    "status": "reserved",
                    "closed_enquiry_id": enquiry["enquiry_id"],
                    "updated_at": now,
                    "updated_by": str(current_user["_id"]),
                }
            },
        )

    # 4. Generate sequential Deal ID and persist deal document (starts in 'closing' stage)
    deal_id = await generate_deal_id(db)
    owner_ask = payload.owner_ask if payload.owner_ask is not None else (float(prop.get("expected_amount", 0.0)) if prop else 0.0)
    final_price = payload.final_price if payload.final_price is not None else (payload.deal_amount if payload.deal_amount is not None else owner_ask)
    deal_amount = payload.deal_amount if payload.deal_amount is not None else final_price
    pay_mode = payload.payment_mode or "token"
    paid_token = float(final_price or 0.0) if pay_mode == "complete" else float(payload.token_amount or 0.0)
    calc_balance = 0.0 if pay_mode == "complete" else max(0.0, float(final_price or 0.0) - paid_token)
    calc_commission = float(payload.final_commission) if payload.final_commission is not None else round(float(final_price or 0.0) * 0.5, 2)
    exec_id = payload.responsible_executive_id or enquiry.get("claimed_by") or enquiry.get("responsible_employee_id") or str(current_user["_id"])
    exec_name = enquiry.get("claimed_by_name") or enquiry.get("responsible_employee_name") or current_user.get("full_name", "Staff Member")

    token_chk = payload.token_checklist.model_dump() if payload.token_checklist else {"token_received": False, "token_receipt_shared": False}
    doc_chk = {
        "aadhaar_first_party": False,
        "aadhaar_second_party": False,
        "pan_or_id": False,
        "rent_agreement_signed": False,
        "police_verification": False,
        "society_noc_move_in": False,
    }

    deal_doc = {
        "deal_id": deal_id,
        "enquiry_id": enquiry["enquiry_id"],
        "customer_id": enquiry.get("customer_id"),
        "customer_name": enquiry.get("customer_name", "Customer"),
        "customer_phone": enquiry.get("customer_phone", ""),
        "property_id": prop["property_id"] if prop else "OTHER",
        "property_society": prop.get("society_name", "") if prop else (payload.external_property_info or "External / Broker Property"),
        "property_location": prop.get("location", "") if prop else "",
        "property_bhk": (prop.get("bhk") or prop.get("property_type", "")) if prop else enquiry.get("bhk", ""),
        "transaction_type": trans_type,
        "conversion_type": payload.conversion_type,
        "external_property_info": payload.external_property_info,
        "deal_stage": "closing",
        "deal_amount": deal_amount,
        "owner_ask": owner_ask,
        "customer_says": payload.customer_says,
        "final_price": final_price,
        "payment_mode": pay_mode,
        "moving_charges": float(payload.moving_charges or 0.0),
        "doc_charges": float(payload.doc_charges or 0.0),
        "final_commission": calc_commission,
        "balance_left": payload.balance_left if payload.balance_left is not None else calc_balance,
        "receipt_generated_at": ensure_utc(payload.receipt_generated_at) if payload.receipt_generated_at else None,
        "receipt_shared_at": ensure_utc(payload.receipt_shared_at) if payload.receipt_shared_at else None,
        "broker_other_details": payload.broker_other_details,
        "deal_date": payload.deal_date or now,
        "token_amount": paid_token,
        "token_date": payload.token_date,
        "final_payment_amount": payload.final_payment_amount,
        "final_payment_date": payload.final_payment_date,
        "token_checklist": token_chk,
        "doc_checklist": doc_chk,
        "first_party_name": payload.first_party_name or (prop.get("owner_name") if prop else None),
        "first_party_phone": payload.first_party_phone or (prop.get("owner_phone") if prop else None),
        "second_party_name": payload.second_party_name or enquiry.get("customer_name"),
        "second_party_phone": payload.second_party_phone or enquiry.get("customer_phone"),
        "tenure_months": payload.tenure_months,
        "lock_in_months": payload.lock_in_months,
        "responsible_executive_id": str(exec_id),
        "responsible_executive_name": exec_name,
        "final_remarks": payload.final_remarks or "Moved to Closing Deals.",
        "created_at": now,
        "updated_at": now,
    }
    deal_res = await db.deals.insert_one(deal_doc)
    deal_doc["_id"] = deal_res.inserted_id

    # 5. Update enquiry to closing (requirement fulfilled, documentation in progress)
    await db.enquiries.update_one(
        {"enquiry_id": enquiry["enquiry_id"]},
        {
            "$set": {
                "status": "closing",
                "has_active_meeting": False,
                "active_meeting_count": 0,
                "closed_at": now,
                "deal_id": deal_id,
                "closed_property_id": deal_doc["property_id"],
                "final_remarks": payload.final_remarks,
                "updated_at": now,
                "updated_by": str(current_user["_id"]),
            }
        },
    )

    # 6. If visit_id or meeting_id provided, mark them completed
    if payload.visit_id:
        v_clean = payload.visit_id.strip().upper()
        await db.visits.update_one(
            {"visit_id": v_clean},
            {
                "$set": {
                    "status": "completed",
                    "outcome": f"Deal Closing ({deal_id} • {deal_doc['property_id']})",
                    "remarks": payload.final_remarks or "Visit moved to closing deal.",
                    "completed_at": now,
                    "updated_at": now,
                }
            },
        )
    if payload.meeting_id:
        await db.meetings.update_one(
            {"id": payload.meeting_id},
            {
                "$set": {
                    "status": "deal_closed",
                    "completed_by_id": str(current_user["_id"]),
                    "completed_by_name": current_user.get("full_name", ""),
                    "completed_at": now,
                    "updated_at": now,
                }
            },
        )

    # 6b. Cancel any pending/overdue follow-up reminders for this closed enquiry
    await db.followups.update_many(
        {
            "enquiry_id": enquiry["enquiry_id"],
            "status": {"$in": ["scheduled", "due", "missed"]},
        },
        {
            "$set": {
                "status": "cancelled",
                "cancellation_reason": "Deal moved to closing / closed",
                "updated_at": now,
            }
        },
    )

    # 7. Broadcast in-app & push notification
    target_property_status = "reserved"
    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title="Deal Moved to Closing",
        body=f"{enquiry.get('customer_name')} started closing on {deal_doc['property_id']} ({target_property_status.capitalize()}) by {exec_name}.",
        notification_type="deal_closing",
        entity_type="deal",
        entity_id=deal_id,
    )

    # 8. Log audit trail across deal, enquiry, and property
    await log_activity(
        db=db,
        event_type="deal.closing_started",
        entity_type="deal",
        entity_id=deal_id,
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={
            "deal_id": deal_id,
            "enquiry_id": enquiry["enquiry_id"],
            "property_id": deal_doc["property_id"],
            "property_status": target_property_status,
            "conversion_type": payload.conversion_type,
            "deal_amount": deal_amount,
            "customer_id": enquiry.get("customer_id"),
        },
    )
    await log_activity(
        db=db,
        event_type="deal.closing_started",
        entity_type="enquiry",
        entity_id=enquiry["enquiry_id"],
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={"deal_id": deal_id, "property_id": deal_doc["property_id"], "message": f"Deal {deal_id} moved to Closing Deals"},
    )
    if prop:
        await log_activity(
            db=db,
            event_type="deal.closing_started",
            entity_type="property",
            entity_id=prop["property_id"],
            actor_id=str(current_user["_id"]),
            actor_name=current_user.get("full_name", ""),
            actor_role=current_user.get("role", ""),
            details={"deal_id": deal_id, "enquiry_id": enquiry["enquiry_id"], "message": f"Property marked {target_property_status} via Deal {deal_id}"},
        )

    from backend.app.api.v1.endpoints.deals import serialize_deal
    return serialize_deal(deal_doc)


@router.post("/{enquiry_id}/abort", response_model=EnquiryResponse)
async def abort_enquiry(
    enquiry_id: str,
    payload: EnquiryAbortRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    PRD Section 5.15: Abort Enquiry.
    - Requires mandatory abort reason and optional remarks.
    - Sets enquiry status to 'aborted' while preserving all history and searchability.
    """
    db = get_database()
    now = datetime.now(timezone.utc)

    enquiry = await get_enquiry_doc(db, enquiry_id)
    if not enquiry:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")

    update_fields = {
        "status": "aborted",
        "customer_id": None,
        "abort_reason": payload.reason.strip(),
        "final_remarks": payload.final_remarks,
        "aborted_at": now,
        "updated_at": now,
        "updated_by": str(current_user["_id"]),
    }

    await db.enquiries.update_one({"enquiry_id": enquiry["enquiry_id"]}, {"$set": update_fields})
    if enquiry.get("customer_id"):
        await log_activity(
            db=db,
            event_type="customer_id.removed",
            entity_type="enquiry",
            entity_id=enquiry["enquiry_id"],
            actor_id=str(current_user["_id"]),
            actor_name=current_user.get("full_name") or current_user.get("email") or "Staff",
            actor_role=current_user.get("role", ""),
            details={"removed_customer_id": enquiry.get("customer_id"), "reason": payload.reason.strip(), "message": f"Customer ID {enquiry.get('customer_id')} removed on enquiry abort"},
        )
    updated = await db.enquiries.find_one({"enquiry_id": enquiry["enquiry_id"]})

    # If linked visit_id provided, update visit outcome
    if payload.visit_id:
        v_clean = payload.visit_id.strip().upper()
        await db.visits.update_one(
            {"visit_id": v_clean},
            {
                "$set": {
                    "outcome": f"Enquiry Aborted: {payload.reason}",
                    "remarks": payload.final_remarks or "Visit concluded with aborted enquiry.",
                    "status": "cancelled",
                    "cancellation_reason": payload.reason,
                    "updated_at": now,
                }
            },
        )

    await log_activity(
        db=db,
        event_type="enquiry.aborted",
        entity_type="enquiry",
        entity_id=enquiry["enquiry_id"],
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={"reason": payload.reason, "remarks": payload.final_remarks},
    )

    return enquiry_doc_to_response(updated)


@router.post("/{enquiry_id}/restore", response_model=EnquiryResponse)
async def restore_enquiry(
    enquiry_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """
    PRD Section 5.16: Restore aborted or archived enquiry back to active pipeline.
    """
    db = get_database()
    now = datetime.now(timezone.utc)

    enquiry = await get_enquiry_doc(db, enquiry_id)
    if not enquiry:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")

    update_fields = {
        "status": "contacted",
        "abort_reason": None,
        "archived_at": None,
        "restored_at": now,
        "updated_at": now,
        "updated_by": str(current_user["_id"]),
    }

    await db.enquiries.update_one({"enquiry_id": enquiry["enquiry_id"]}, {"$set": update_fields})
    updated = await db.enquiries.find_one({"enquiry_id": enquiry["enquiry_id"]})

    await log_activity(
        db=db,
        event_type="enquiry.restored",
        entity_type="enquiry",
        entity_id=enquiry["enquiry_id"],
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={"restored_status": "contacted", "previous_status": enquiry.get("status")},
    )

    return enquiry_doc_to_response(updated)


@router.get("/{enquiry_id}/timeline", dependencies=[Depends(require_trial_blocked("Activity History"))])
async def get_enquiry_timeline(
    enquiry_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Retrieve full chronological action timeline of an enquiry across all staff interactions:
    Status changes, site visits, follow-up calls, notes, and deal progress.
    """
    db = get_database()
    role = (current_user.get("role") or "executive").lower()
    if role == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot access enquiry timeline.")
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")
    if role == "executive" and not _can_executive_access_enquiry(doc, str(current_user["_id"])):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This enquiry is assigned to another executive.")

    # Pre-fetch users to resolve real human names (never generic "Field Executive" or "Staff Member")
    users_list = await db.users.find({}).to_list(200)
    user_name_map = {}
    for u in users_list:
        uid = str(u["_id"])
        uname = u.get("full_name") or u.get("name") or u.get("email") or ""
        if uname:
            user_name_map[uid] = uname
            if u.get("email"):
                user_name_map[u["email"]] = uname
    fallback_user_name = next((u.get("full_name") or u.get("name") for u in users_list if u.get("full_name") or u.get("name")), current_user.get("full_name", "Admin"))

    role = (current_user.get("role") or "executive").lower()
    user_id_str = str(current_user["_id"])
    is_reassigned = bool(doc.get("reassigned_at"))

    events = []

    # 1. Activity events
    has_created_event = False
    event_title_map = {
        "enquiry.created": "Enquiry Created",
        "enquiry.updated": "Enquiry Updated",
        "enquiry.claimed": "Executive Assigned (Claimed)",
        "enquiry.reassigned": "Assignment Changed",
        "enquiry.status_changed": "Enquiry Status Updated",
        "enquiry.mobile_visibility_updated": "Field Visibility Updated",
        "visit.scheduled": "Visit Scheduled",
        "visit.rescheduled": "Visit Rescheduled",
        "visit.completed": "Visit Completed",
        "visit.cancelled": "Visit Cancelled",
        "visit.reassigned": "Visit Assigned",
        "meeting.scheduled": "Meeting Scheduled",
        "meeting.assigned": "Meeting Assigned",
        "meeting.rescheduled": "Meeting Rescheduled",
        "meeting.deal_closed": "Meeting Completed (Deal Closing)",
        "meeting.followup": "Meeting Follow-up Logged",
        "meeting.failed": "Meeting Marked Unsuccessful",
        "meeting.field_notified": "Meeting Notes Submitted by Field Executive",
        "followup.created": "Follow-up Created",
        "followup.rescheduled": "Follow-up Rescheduled",
        "followup.completed": "Follow-up Completed",
        "followup.cancelled": "Follow-up Cancelled",
        "deal.created": "Deal Created",
        "deal.finalized": "Deal Closed",
        "deal.abort_requested": "Deal Abort Requested",
        "deal.abort_approved": "Deal Aborted",
    }
    activity_cursor = db.activity_events.find({
        "entity_type": "enquiry",
        "entity_id": doc["enquiry_id"],
        "event_type": {"$nin": ["enquiry.viewed", "property.viewed"]},
    }).sort("created_at", -1).limit(100)
    for act in await activity_cursor.to_list(length=100):
        ev_type = str(act.get("event_type") or "action")
        if ev_type == "enquiry.created":
            has_created_event = True
        act_user_id = str(act.get("user_id") or act.get("actor_id") or "")
        # Privacy rule: Executives see only own activity notes unless Admin reassigned this lead
        if role == "executive" and not is_reassigned and ev_type in ("enquiry.updated", "followup.created") and act_user_id and act_user_id != user_id_str:
            continue

        details = act.get("details") or {}
        changed_fields = details.get("updated_fields")
        desc = details.get("message") or details.get("remarks") or details.get("reason") or details.get("notes") or (
            f"Changed from {details.get('old_status')} to {details.get('new_status')}" if "new_status" in details
            else f"Updated: {', '.join(changed_fields)}" if changed_fields
            else f"Reassigned from {details.get('from')} to {details.get('to')}" if "from" in details and "to" in details
            else ""
        )
        ts = ensure_utc(act.get("created_at"))
        act_actor = (
            user_name_map.get(act_user_id)
            or act.get("actor_name")
            or current_user.get("full_name")
            or fallback_user_name
        )
        events.append({
            "id": str(act["_id"]),
            "type": "activity",
            "event_type": ev_type,
            "actor_name": act_actor,
            "actor_role": act.get("actor_role") or "staff",
            "assigned_to_name": details.get("to") or details.get("assigned_to_name"),
            "title": event_title_map.get(ev_type, ev_type.replace(".", " — ").replace("_", " ").title()),
            "description": desc or "Action recorded on enquiry",
            "details": details,
            "timestamp": ts.isoformat() if ts else None,
        })

    if not has_created_event and doc.get("created_at"):
        c_ts = ensure_utc(doc.get("created_at"))
        c_actor = user_name_map.get(str(doc.get("created_by") or "")) or doc.get("created_by_name") or fallback_user_name
        events.append({
            "id": f"enq-created-{doc['enquiry_id']}",
            "type": "activity",
            "event_type": "enquiry.created",
            "actor_name": c_actor,
            "actor_role": "staff",
            "title": "Enquiry Created",
            "description": f"Created enquiry for {doc.get('customer_name') or doc['enquiry_id']} ({doc.get('looking_for') or 'Requirement'})",
            "details": {"looking_for": doc.get("looking_for"), "lead_source": doc.get("lead_source")},
            "timestamp": c_ts.isoformat() if c_ts else None,
        })

    # 2. Visits linked to this enquiry
    visits_cursor = db.visits.find({"enquiry_id": doc["enquiry_id"]}).sort("created_at", -1).limit(30)
    for v in await visits_cursor.to_list(length=30):
        v_status = str(v.get("status") or "scheduled").replace("_", " ").title()
        v_title = f"Site Visit #{v.get('visit_id')} • {v.get('property_society') or v.get('property_id')} ({v_status})"
        v_parts = [f"Status: {v_status}"]
        if v.get("outcome"):
            v_parts.append(f"Outcome: {v.get('outcome')}")
        if v.get("remarks"):
            v_parts.append(f"Notes: {v.get('remarks')}")
        if v.get("reschedule_reason"):
            v_parts.append(f"Reschedule Reason: {v.get('reschedule_reason')}")

        v_ts = ensure_utc(v.get("completed_at") or v.get("updated_at") or v.get("created_at") or v.get("scheduled_at"))
        v_sched = ensure_utc(v.get("scheduled_at"))
        assigned_val = str(v.get("assigned_to") or "")
        claimed_val = str(v.get("claimed_by") or "")
        created_val = str(v.get("created_by") or "")
        assigned_name = user_name_map.get(assigned_val) or v.get("assigned_to_name") or v.get("assigned_name")
        v_actor = (
            assigned_name
            or user_name_map.get(claimed_val)
            or user_name_map.get(created_val)
            or v.get("claimed_by_name")
            or current_user.get("full_name")
            or fallback_user_name
        )
        events.append({
            "id": str(v["_id"]),
            "type": "visit",
            "event_type": f"visit.{v.get('status', 'scheduled')}",
            "actor_name": v_actor,
            "actor_role": "field_executive" if assigned_val else "executive",
            "assigned_to_name": assigned_name,
            "title": v_title,
            "description": " | ".join(v_parts),
            "details": {
                "visit_id": v.get("visit_id"),
                "property_id": v.get("property_id"),
                "status": v.get("status"),
                "outcome": v.get("outcome"),
                "remarks": v.get("remarks"),
                "reschedule_reason": v.get("reschedule_reason"),
                "scheduled_by_name": v.get("scheduled_by_name") or user_name_map.get(created_val),
                "assigned_to_name": assigned_name,
            },
            "timestamp": v_ts.isoformat() if v_ts else None,
            "scheduled_at": v_sched.isoformat() if v_sched else None,
        })

    # 3. Followups linked to this enquiry
    followups_cursor = db.followups.find({"enquiry_id": doc["enquiry_id"]}).sort("created_at", -1).limit(20)
    for f in await followups_cursor.to_list(length=20):
        resp_id = str(f.get("responsible_user_id") or f.get("created_by") or "")
        # Privacy rule: Executive only sees own follow-ups unless Admin reassigned this lead
        if role == "executive" and not is_reassigned and resp_id and resp_id != user_id_str:
            continue

        f_desc = f.get("notes", "Follow-up logged")
        if f.get("remarks"):
            f_desc += f" | Response: {f.get('remarks')}"
        f_ts = ensure_utc(f.get("created_at") or f.get("scheduled_at"))
        f_actor = (
            user_name_map.get(resp_id)
            or f.get("responsible_name")
            or f.get("creator_name")
            or current_user.get("full_name")
            or fallback_user_name
        )
        events.append({
            "id": str(f["_id"]),
            "type": "followup",
            "event_type": "followup_call",
            "actor_name": f_actor,
            "actor_role": "executive",
            "title": f"Follow-up Call • {f.get('status', '').title()}",
            "description": f_desc,
            "timestamp": f_ts.isoformat() if f_ts else None,
        })

    # 4. Meetings linked to this enquiry
    meetings_cursor = db.meetings.find({"enquiry_id": doc["enquiry_id"]}).sort("created_at", -1).limit(20)
    for m in await meetings_cursor.to_list(length=20):
        m_ts = ensure_utc(m.get("created_at") or m.get("scheduled_at"))
        m_status = str(m.get("status", "scheduled")).replace("_", " ").title()
        m_desc = f"Status: {m_status}"
        if m.get("property_id"):
            m_desc += f" | Property #{m['property_id']}"
        if m.get("outcome"):
            m_desc += f" | Outcome: {str(m.get('outcome')).replace('_', ' ').title()}"
        if m.get("failure_reason"):
            m_desc += f" | Failure Reason: {m['failure_reason']}"
        if m.get("notes"):
            m_desc += f" | Notes: {m['notes']}"
        events.append({
            "id": str(m["_id"]),
            "type": "meeting",
            "event_type": f"meeting.{m.get('status', 'scheduled')}",
            "actor_name": m.get("scheduled_by_name") or m.get("responsible_user_name") or current_user.get("full_name") or fallback_user_name,
            "actor_role": "executive",
            "title": f"Meeting #{m.get('meeting_id') or m.get('id') or ''} - {m_status}".replace('##', '#').strip(),
            "description": m_desc,
            "timestamp": m_ts.isoformat() if m_ts else None,
        })

    # 5. Deals linked to this enquiry (closing/closed/voided/aborted logs)
    deals_cursor = db.deals.find({"enquiry_id": doc["enquiry_id"]}).sort("created_at", -1).limit(20)
    deal_ids = []
    for d in await deals_cursor.to_list(length=20):
        deal_id = d.get("deal_id") or str(d.get("_id"))
        deal_ids.append(deal_id)
        d_ts = ensure_utc(d.get("updated_at") or d.get("closed_at") or d.get("created_at") or d.get("deal_date"))
        stage = str(d.get("deal_stage") or d.get("status") or "closed").replace("_", " ").title()
        d_desc = f"Stage: {stage}"
        if d.get("property_id"):
            d_desc += f" | Property #{d.get('property_id')}"
        if d.get("final_price") is not None:
            d_desc += f" | Final: {d.get('final_price')}"
        elif d.get("deal_amount") is not None:
            d_desc += f" | Amount: {d.get('deal_amount')}"
        if d.get("final_remarks"):
            d_desc += f" | Remarks: {d.get('final_remarks')}"
        if d.get("void_reason"):
            d_desc += f" | Reason: {d.get('void_reason')}"
        events.append({
            "id": str(d["_id"]),
            "type": "deal",
            "event_type": f"deal.{str(d.get('deal_stage') or d.get('status') or 'closed').lower()}",
            "actor_name": d.get("responsible_executive_name") or current_user.get("full_name") or fallback_user_name,
            "actor_role": "executive",
            "title": f"Deal {deal_id} - {stage}",
            "description": d_desc,
            "timestamp": d_ts.isoformat() if d_ts else None,
        })

    # 6. Deal activity events (checklist/finalize/void/request logs) linked to these deals
    if deal_ids:
        deal_act_cursor = db.activity_events.find({
            "entity_type": "deal",
            "entity_id": {"$in": deal_ids},
        }).sort("created_at", -1).limit(50)
        for act in await deal_act_cursor.to_list(length=50):
            details = act.get("details", {})
            desc = details.get("message") or details.get("reason") or details.get("remarks") or ""
            ts = ensure_utc(act.get("created_at"))
            act_actor = act.get("actor_name") or current_user.get("full_name") or fallback_user_name
            ev_type = str(act.get("event_type") or "deal.activity")
            events.append({
                "id": str(act["_id"]),
                "type": "deal",
                "event_type": ev_type,
                "actor_name": act_actor,
                "actor_role": act.get("actor_role") or "staff",
                "title": event_title_map.get(ev_type, ev_type.replace(".", " — ").replace("_", " ").title()),
                "description": desc or "Deal activity recorded",
                "details": details,
                "timestamp": ts.isoformat() if ts else None,
            })

    # Sort all events chronologically descending (newest first)
    events.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    return {"enquiry_id": doc["enquiry_id"], "events": events}


@router.patch("/{enquiry_id}/mobile-visibility", response_model=EnquiryResponse, summary="Admin toggles Customer mobile visibility for Field Staff")
async def update_enquiry_mobile_visibility(
    enquiry_id: str,
    payload: dict,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")

    allow_val = bool(payload.get("allow_customer_mobile", True))
    now = datetime.now(timezone.utc)
    await db.enquiries.update_one(
        {"enquiry_id": doc["enquiry_id"]},
        {"$set": {"allow_customer_mobile": allow_val, "updated_at": now, "updated_by": str(current_user["_id"])}},
    )
    updated = await db.enquiries.find_one({"enquiry_id": doc["enquiry_id"]})
    actor_name = current_user.get("full_name") or current_user.get("email") or "Admin"
    await log_activity(
        db=db,
        event_type="enquiry.mobile_visibility_updated",
        entity_type="enquiry",
        entity_id=doc["enquiry_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=current_user.get("role", "admin"),
        details={"allow_customer_mobile": allow_val, "message": f"Customer mobile visibility set to {allow_val} by {actor_name}"},
    )
    return enquiry_doc_to_response(updated)


@router.get("/{enquiry_id}/dossier")
async def get_enquiry_dossier(
    enquiry_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Unified standalone Enquiry Dossier: enquiry details, visits, meetings, follow-ups, matched properties, timeline, and other active enquiries for the same phone."""
    db = get_database()
    role = (current_user.get("role") or "executive").lower()
    if role == "field_executive":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Field Executives cannot access enquiry dossiers.")

    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Enquiry '{enquiry_id}' not found.")
    if role == "executive" and not _can_executive_access_enquiry(doc, str(current_user["_id"])):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This enquiry is assigned to another executive.")

    eid = doc["enquiry_id"]
    enq_resp = enquiry_doc_to_response(doc)

    # Other active enquiries with the same normalized phone (separate records, surfaced as context)
    other_active_enquiries = []
    phone_norm = doc.get("customer_phone_normalized") or normalize_phone(doc.get("customer_phone") or "")
    if phone_norm:
        closed_st = ["deal_closed", "aborted", "not_interested", "fulfilled", "closing"]
        other_cursor = db.enquiries.find({
            "enquiry_id": {"$ne": eid},
            "status": {"$nin": closed_st},
            "$or": [
                {"customer_phone_normalized": phone_norm},
                {"alternate_phone_normalized": phone_norm},
                {"whatsapp_phone_normalized": phone_norm},
            ],
        }).sort("created_at", -1).limit(20)
        for o in await other_cursor.to_list(length=20):
            can_open = role in ("super_admin", "admin") or _can_executive_access_enquiry(o, str(current_user["_id"]))
            other_active_enquiries.append({
                "enquiry_id": o["enquiry_id"],
                "customer_name": o.get("customer_name", "Unknown"),
                "looking_for": o.get("looking_for", ""),
                "transaction_type": o.get("transaction_type", "rent"),
                "budget_min": float(o.get("budget_min", 0.0)),
                "budget_max": float(o.get("budget_max", 0.0)),
                "status": o.get("status", "new"),
                "claimed_by_name": o.get("claimed_by_name") or o.get("responsible_employee_name"),
                "can_open": can_open,
            })

    visits_docs = await db.visits.find({"enquiry_id": eid}).sort("scheduled_at", -1).limit(50).to_list(length=50)
    meetings_docs = await db.meetings.find({"enquiry_id": eid}).sort("scheduled_at", -1).limit(50).to_list(length=50)
    followups_docs = await db.followups.find({"enquiry_id": eid}).sort("scheduled_at", -1).limit(50).to_list(length=50)

    def _clean(item: dict) -> dict:
        out = {**item}
        if not out.get("id"):
            out["id"] = str(item["_id"])
        elif str(out.get("id", "")).upper().startswith("MTG") and not out.get("meeting_id"):
            out["meeting_id"] = out["id"]
        out.pop("_id", None)
        for k, v in list(out.items()):
            if isinstance(v, datetime):
                out[k] = ensure_utc(v).isoformat()
        return out

    # Matched available properties
    prop_query: dict = {"status": "available", "transaction_type": doc.get("transaction_type", "rent")}
    if doc.get("budget_max") and float(doc.get("budget_max", 0)) > 0:
        prop_query["expected_amount"] = {"$lte": float(doc["budget_max"]) * 1.25}
    matched_docs = await db.properties.find(prop_query).sort("created_at", -1).limit(20).to_list(length=20)

    timeline_res = await get_enquiry_timeline(eid, current_user)

    return {
        "enquiry": enq_resp,
        "other_active_enquiries": other_active_enquiries,
        "visits": [_clean(v) for v in visits_docs],
        "meetings": [_clean(m) for m in meetings_docs],
        "followups": [_clean(f) for f in followups_docs],
        "matched_properties": [_clean(p) for p in matched_docs],
        "timeline": timeline_res.get("events", []),
    }


@router.delete("/{enquiry_id}", status_code=status.HTTP_200_OK)
async def delete_enquiry(
    enquiry_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """Super Admin and Admin permanent deletion of an enquiry."""
    db = get_database()
    doc = await get_enquiry_doc(db, enquiry_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Enquiry '{enquiry_id}' not found.",
        )

    eid = doc["enquiry_id"]
    linked_visits = await db.visits.find({"enquiry_id": eid}, {"visit_id": 1}).to_list(length=500)
    deleted_visit_ids = [v["visit_id"] for v in linked_visits if v.get("visit_id")]

    await db.enquiries.delete_one({"enquiry_id": eid})
    visits_del = await db.visits.delete_many({"enquiry_id": eid})
    meetings_del = await db.meetings.delete_many({"enquiry_id": eid})
    followups_del = await db.followups.delete_many({"enquiry_id": eid})
    await db.tasks.delete_many({"entity_type": "enquiry", "entity_id": eid})
    await db.notifications.delete_many({"entity_type": "enquiry", "entity_id": eid})

    await log_activity(
        db=db,
        event_type="enquiry.deleted",
        entity_type="enquiry",
        entity_id=eid,
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={
            "deleted_enquiry_id": eid,
            "customer_id": doc.get("customer_id"),
            "customer_name": doc.get("customer_name"),
            "looking_for": doc.get("looking_for"),
            "deleted_visit_ids": deleted_visit_ids,
            "deleted_visits_count": visits_del.deleted_count,
            "deleted_meetings_count": meetings_del.deleted_count,
            "deleted_followups_count": followups_del.deleted_count,
            "deleted_followups_count": followups_del.deleted_count,
        },
    )

    return {"detail": f"Enquiry '{doc['enquiry_id']}' permanently deleted by Super Admin."}

