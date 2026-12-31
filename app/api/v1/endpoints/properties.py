import math
import re
from datetime import datetime, timezone, timedelta
from typing import Optional
from bson import ObjectId
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pymongo.errors import DuplicateKeyError

from backend.app.core.deps import get_current_user, get_current_user_and_session, require_roles, require_trial_blocked, is_trial_context
from backend.app.core.database import get_database
from backend.app.core.datetime_utils import ensure_utc
from backend.app.schemas.property import (
    PropertyCreate,
    PropertyUpdate,
    PropertyResponse,
    PropertyListResponse,
)
from backend.app.services.property_service import (
    generate_property_id,
    normalize_phone,
    log_activity,
)
from backend.app.services.notification_service import create_in_app_notification, broadcast_notification

router = APIRouter()


async def _notify_admin_15day_pending(db, prop_doc: dict):
    """Notify Admin/Super Admin with inventory details when any of the 3 15-Day Policy items (Photos, Video, Posting/Listing) is not done."""
    if not prop_doc:
        return
    is_15 = prop_doc.get("policy_plan") == "15_days" or prop_doc.get("priority_status") == "top_priority"
    if not is_15:
        return
    if prop_doc.get("status") in ("rented", "sold", "closed", "archived", "unavailable"):
        return
    vc = prop_doc.get("verification_checklist") or {}
    missing = []
    if not bool((vc.get("photos_collected") or {}).get("checked")):
        missing.append("Photos Capture")
    if not bool((vc.get("video_collected") or {}).get("checked")):
        missing.append("Video Capture")
    if not bool((vc.get("posted_listed") or {}).get("checked")):
        missing.append("Posting & Listing")
    if not missing:
        return

    pid = prop_doc["property_id"]
    society = prop_doc.get("society_name") or prop_doc.get("location") or pid
    ptype = prop_doc.get("property_type") or "Property"
    ttype = str(prop_doc.get("transaction_type") or "rent").upper()
    amt = float(prop_doc.get("expected_amount") or 0)
    owner = prop_doc.get("owner_name") or "Owner"
    loc = prop_doc.get("location") or ""
    body = f"{ptype} ({ttype}) in {society}{', ' + loc if loc else ''} • ₹{amt:,.0f} • Owner: {owner}. Pending: {', '.join(missing)}."

    # Avoid duplicate identical unread alerts for the same property
    existing_unread = await db.notifications.find_one({
        "entity_type": "property",
        "entity_id": pid,
        "notification_type": "policy_15_pending",
        "is_read": False,
        "body": body,
    })
    if existing_unread:
        return

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title=f"15-Day Policy Pending: {pid} ({society})",
        body=body,
        notification_type="policy_15_pending",
        entity_type="property",
        entity_id=pid,
    )


async def _ensure_location_in_master_data(db, location_name: Optional[str], actor_id: str) -> None:
    """Auto-save custom/new location into master_data (category='location') so it appears in Inventory & Enquiries."""
    loc = (location_name or "").strip()
    if not loc or loc.lower() in ("other", "n/a", "na", "none"):
        return
    existing = await db.master_data.find_one({
        "category": "location",
        "value": {"$regex": f"^{re.escape(loc)}$", "$options": "i"},
    })
    if existing:
        if not existing.get("is_active", True):
            await db.master_data.update_one({"_id": existing["_id"]}, {"$set": {"is_active": True}})
        return
    now = datetime.now(timezone.utc)
    await db.master_data.insert_one({
        "category": "location",
        "label": loc,
        "value": loc,
        "is_active": True,
        "created_by": actor_id,
        "created_at": now,
        "updated_at": now,
    })


async def get_property_doc(db, property_id: str):
    """Fetch property by property_id or MongoDB _id."""
    clean = str(property_id).strip()
    query_list = [
        {"property_id": clean},
        {"property_id": clean.upper()},
        {"property_id": {"$regex": f"^{re.escape(clean)}$", "$options": "i"}},
    ]
    if ObjectId.is_valid(clean):
        query_list.append({"_id": ObjectId(clean)})
    return await db.properties.find_one({"$or": query_list})


def property_doc_to_response(doc: dict, mask_owner_mobile: bool = False) -> PropertyResponse:
    hide_owner_phone = mask_owner_mobile and not bool(doc.get("allow_owner_mobile", True))
    soc_id = doc.get("society_id", "")
    prop_id = doc["property_id"]
    return PropertyResponse(
        id=str(doc["_id"]),
        property_id=prop_id,
        display_prop_id=f"{soc_id} / {prop_id}" if soc_id else prop_id,
        transaction_type=doc.get("transaction_type", "rent"),
        property_type=doc["property_type"],
        property_types=doc.get("property_types") or ([s.strip() for s in str(doc.get("property_type", "")).split(",") if s.strip()] if doc.get("property_type") else []),
        bhk=doc.get("bhk"),
        floor=doc.get("floor"),
        tower=doc.get("tower"),
        additional_rooms=doc.get("additional_rooms", []),
        society_id=soc_id,
        society_name=doc.get("society_name", ""),
        location=doc.get("location", ""),
        expected_amount=float(doc.get("expected_amount", 0.0)),
        currency=doc.get("currency", "INR"),
        is_external=bool(doc.get("is_external", False)),
        unavailable_reason=doc.get("unavailable_reason"),
        negotiable=bool(doc.get("negotiable", False)),
        security_deposit=float(doc["security_deposit"]) if doc.get("security_deposit") is not None else None,
        maintenance_mode=doc.get("maintenance_mode", "included"),
        maintenance_amount=float(doc["maintenance_amount"]) if doc.get("maintenance_amount") is not None else None,
        additional_charges=doc.get("additional_charges", []),
        owner_name=doc.get("owner_name", ""),
        owner_phone="" if hide_owner_phone else doc.get("owner_phone", ""),
        owner_alt_phone="" if hide_owner_phone else doc.get("owner_alt_phone"),
        owner_phone_normalized="" if hide_owner_phone else doc.get("owner_phone_normalized", ""),
        agent_name=doc.get("agent_name"),
        agent_phone=doc.get("agent_phone"),
        agent_phone_normalized=doc.get("agent_phone_normalized"),
        tenant_type=doc.get("tenant_type"),
        status=doc.get("status", "available"),
        notes=doc.get("notes"),
        area_sqft=float(doc["area_sqft"]) if doc.get("area_sqft") is not None else None,
        furnishing=doc.get("furnishing"),
        furnishing_options=doc.get("furnishing_options") or ([s.strip() for s in str(doc.get("furnishing", "")).split(",") if s.strip()] if doc.get("furnishing") else []),
        referred_by=doc.get("referred_by"),
        generated_via=doc.get("generated_via"),
        generated_via_other=doc.get("generated_via_other"),
        owner_giving_brokerage=bool(doc.get("owner_giving_brokerage", True)),
        allow_owner_mobile=bool(doc.get("allow_owner_mobile", True)),
        property_images=doc.get("property_images", []),
        live_video_recorded=bool(doc.get("live_video_recorded", False)),
        live_video_url=doc.get("live_video_url"),
        is_verified=bool(doc.get("is_verified", False)),
        verification_checklist=doc.get("verification_checklist", {}),
        verification_links=doc.get("verification_links"),
        verified_by=str(doc["verified_by"]) if doc.get("verified_by") else None,
        verified_by_name=doc.get("verified_by_name"),
        verified_at=ensure_utc(doc.get("verified_at")),
        priority_status=doc.get("priority_status", "normal"),
        policy_plan=doc.get("policy_plan", "none"),
        policy_agreement_signed=bool(doc.get("policy_agreement_signed", False)),
        policy_token_amount=float(doc["policy_token_amount"]) if doc.get("policy_token_amount") is not None else None,
        policy_token_status=doc.get("policy_token_status", "none"),
        policy_start_date=ensure_utc(doc.get("policy_start_date")),
        created_by=str(doc.get("created_by", "")),
        created_by_name=doc.get("created_by_name"),
        updated_by=str(doc.get("updated_by", "")) if doc.get("updated_by") else None,
        created_at=ensure_utc(doc.get("created_at")) or datetime.now(timezone.utc),
        updated_at=ensure_utc(doc.get("updated_at")) or datetime.now(timezone.utc),
        archived_at=ensure_utc(doc.get("archived_at")),
        archived_by=str(doc.get("archived_by")) if doc.get("archived_by") else None,
    )


@router.get("", response_model=PropertyListResponse)
async def list_properties(
    search: Optional[str] = Query(None, description="Search by ID, society, location, owner name or phone"),
    transaction_type: Optional[str] = Query(None, pattern="^(rent|sale)$"),
    property_type: Optional[str] = None,
    society_id: Optional[str] = None,
    location: Optional[str] = None,
    status: Optional[str] = None,
    min_price: Optional[float] = Query(None, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    tenant_type: Optional[str] = None,
    maintenance_mode: Optional[str] = None,
    include_archived: bool = Query(False, description="Whether to include archived properties"),
    is_external: Optional[bool] = Query(None, description="Filter external vs internal properties"),
    sort_by: str = Query("newest", pattern="^(newest|oldest|price_asc|price_desc|recently_updated)$"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    """PRD REQ-PROP-02: Server-side search, filtering, and pagination of company property inventory."""
    db = get_database()
    query: dict = {}

    if is_external is True:
        query["is_external"] = True
    elif is_external is False:
        query["is_external"] = {"$ne": True}

    # Handle status & archive filter (hide rented/sold/closed/archived/unavailable from active pool by default)
    if status:
        if status in ("archived", "unavailable"):
            query["status"] = {"$in": ["archived", "unavailable"]}
        else:
            query["status"] = status
    elif not include_archived:
        query["status"] = {"$nin": ["archived", "unavailable", "rented", "sold", "closed"]}

    # Exact or category filters
    if transaction_type:
        query["transaction_type"] = transaction_type
    if property_type:
        query["property_type"] = property_type
    if society_id:
        query["society_id"] = society_id
    if location:
        query["location"] = {"$regex": re.escape(location), "$options": "i"}
    if tenant_type:
        query["tenant_type"] = tenant_type
    if maintenance_mode:
        query["maintenance_mode"] = maintenance_mode

    # Price range filter
    if min_price is not None or max_price is not None:
        price_filter = {}
        if min_price is not None:
            price_filter["$gte"] = min_price
        if max_price is not None:
            price_filter["$lte"] = max_price
        query["expected_amount"] = price_filter

    # Global search query across fields
    if search and search.strip():
        term = search.strip()
        escaped_term = re.escape(term)
        normalized_num = normalize_phone(term)
        or_clauses = [
            {"property_id": {"$regex": escaped_term, "$options": "i"}},
            {"unit_number": {"$regex": escaped_term, "$options": "i"}},
            {"society_name": {"$regex": escaped_term, "$options": "i"}},
            {"location": {"$regex": escaped_term, "$options": "i"}},
            {"owner_name": {"$regex": escaped_term, "$options": "i"}},
            {"property_type": {"$regex": escaped_term, "$options": "i"}},
        ]
        if normalized_num:
            or_clauses.append({"owner_phone_normalized": {"$regex": normalized_num}})
        query["$or"] = or_clauses

    # Sorting
    sort_spec = [("created_at", -1)]
    if sort_by == "oldest":
        sort_spec = [("created_at", 1)]
    elif sort_by == "price_asc":
        sort_spec = [("expected_amount", 1)]
    elif sort_by == "price_desc":
        sort_spec = [("expected_amount", -1)]
    elif sort_by == "recently_updated":
        sort_spec = [("updated_at", -1)]

    skip = (page - 1) * limit
    total = await db.properties.count_documents(query)
    cursor = db.properties.find(query).sort(sort_spec).skip(skip).limit(limit)
    items_docs = await cursor.to_list(length=limit)

    is_fe = (current_user.get("role") or "").lower() == "field_executive"
    return PropertyListResponse(
        items=[property_doc_to_response(d, mask_owner_mobile=is_fe) for d in items_docs],
        total=total,
        page=page,
        limit=limit,
        pages=math.ceil(total / limit) if total > 0 else 0,
    )


@router.get("/external-brokers", summary="Admin list of all External Brokers & Outside Properties")
async def list_external_brokers(
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """Addendum Rule 7: View & manage all External Brokers and Outside Properties across visits/inventory."""
    db = get_database()
    outside_visits = await db.visits.find({"property_id": "OTHER"}).sort("created_at", -1).to_list(length=200)
    other_props = await db.properties.find({"generated_via": "Other"}).sort("created_at", -1).to_list(length=200)
    items = []
    for v in outside_visits:
        items.append({
            "source_type": "visit_outside_property",
            "visit_id": v.get("visit_id"),
            "label": v.get("external_property_label") or "Outside Property",
            "source_name": v.get("external_property_source"),
            "external_id": v.get("external_property_id"),
            "details": v.get("external_property_details"),
            "customer_name": v.get("customer_name"),
            "created_at": ensure_utc(v.get("created_at")),
        })
    for p in other_props:
        other_info = p.get("generated_via_other") or {}
        items.append({
            "source_type": "inventory_other_broker",
            "property_id": p.get("property_id"),
            "label": f"{p.get('society_name', '')} {p.get('unit_number', '')}".strip(),
            "source_name": other_info.get("name"),
            "phone": other_info.get("phone"),
            "details": other_info.get("details"),
            "created_at": ensure_utc(p.get("created_at")),
        })
    return {"items": items, "total": len(items)}


@router.post("/{property_id}/policy-task", summary="Admin assign or complete 15-Day Policy task")
async def manage_policy_task(
    property_id: str,
    payload: dict,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive", "field_executive"])),
):
    """Addendum Rule 8: Assign and track 15-Day Policy task completion (PENDING -> COMPLETED)."""
    db = get_database()
    prop = await get_property_doc(db, property_id)
    if not prop:
        raise HTTPException(status_code=404, detail=f"Property '{property_id}' not found")
    role = current_user.get("role", "executive")
    if role == "executive":
        raise HTTPException(status_code=403, detail="Executives cannot manage 15-Day Policy tasks (Admin only)")
    now = datetime.now(timezone.utc)
    action = payload.get("action", "assign")
    if action == "assign":
        if role not in ("super_admin", "admin"):
            raise HTTPException(status_code=403, detail="Only Admin can assign 15-Day Policy tasks")
        await db.properties.update_one(
            {"property_id": prop["property_id"]},
            {"$set": {
                "policy_task_status": "PENDING",
                "policy_task_assigned_to": payload.get("assigned_to"),
                "policy_task_notes": payload.get("notes"),
                "policy_task_assigned_at": now,
                "updated_at": now,
            }},
        )
    else:
        await db.properties.update_one(
            {"property_id": prop["property_id"]},
            {"$set": {
                "policy_task_status": "COMPLETED",
                "policy_task_proof": payload.get("proof") or "Photo/Video/Listing verified",
                "policy_task_completed_by": current_user.get("full_name") or current_user.get("email"),
                "policy_task_completed_at": now,
                "updated_at": now,
            }},
        )
    updated = await db.properties.find_one({"property_id": prop["property_id"]})
    return {
        "property_id": prop["property_id"],
        "policy_task_status": updated.get("policy_task_status"),
        "policy_task_assigned_to": updated.get("policy_task_assigned_to"),
        "policy_task_completed_at": ensure_utc(updated.get("policy_task_completed_at")),
    }


@router.post("", response_model=PropertyResponse, status_code=status.HTTP_201_CREATED)
async def create_property(
    prop_in: PropertyCreate,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
    auth_data: dict = Depends(get_current_user_and_session),
):
    """
    Create property with server-generated unique Property ID.
    Only Super Admin and Admin can add properties (Executives & Field Sales are read-only).
    """
    db = get_database()
    if getattr(prop_in, "is_external", False) and is_trial_context(auth_data.get("session")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="External properties are not available in the Trial app.",
        )

    # Look up society to ensure validity and cache society_name
    soc_query = {"society_id": prop_in.society_id}
    if ObjectId.is_valid(prop_in.society_id):
        soc_query = {"$or": [{"society_id": prop_in.society_id}, {"_id": ObjectId(prop_in.society_id)}]}
    society = await db.societies.find_one(soc_query)
    if not society:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Society with ID '{prop_in.society_id}' does not exist.",
        )

    now = datetime.now(timezone.utc)
    owner_norm = normalize_phone(prop_in.owner_phone or "") if prop_in.owner_phone else ""
    # Duplicate Property Guard: prevent same owner + society + config + price active duplicate
    if owner_norm:
        dup_prop = await db.properties.find_one({
            "society_id": society["society_id"],
            "owner_phone_normalized": owner_norm,
            "property_type": prop_in.property_type,
            "expected_amount": prop_in.expected_amount,
            "status": {"$ne": "archived"},
        })
        if dup_prop:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Duplicate property already exists ({dup_prop['property_id']}) for this owner, society, configuration, and price.",
            )

    max_retries = 10

    for attempt in range(max_retries):
        property_id = generate_property_id()
        doc = prop_in.model_dump()
        doc["property_id"] = property_id
        doc["society_id"] = society["society_id"]
        doc["society_name"] = society["name"]
        doc["owner_phone_normalized"] = owner_norm
        doc["agent_phone_normalized"] = normalize_phone(prop_in.agent_phone) if prop_in.agent_phone else None
        if doc.get("policy_plan") == "15_days" and doc.get("policy_agreement_signed"):
            doc["priority_status"] = "top_priority"
        doc["created_by"] = str(current_user["_id"])
        doc["created_by_name"] = current_user.get("full_name", "")
        doc["created_at"] = now
        doc["updated_at"] = now
        doc["archived_at"] = None
        doc["archived_by"] = None

        try:
            result = await db.properties.insert_one(doc)
            doc["_id"] = result.inserted_id
            await _ensure_location_in_master_data(db, prop_in.location, str(current_user["_id"]))

            # Log audit event
            await log_activity(
                db=db,
                event_type="property.created",
                entity_type="property",
                entity_id=property_id,
                actor_id=str(current_user["_id"]),
                actor_name=current_user.get("full_name", ""),
                actor_role=current_user.get("role", ""),
                details={
                    "property_id": property_id,
                    "transaction_type": prop_in.transaction_type,
                    "property_type": prop_in.property_type,
                    "society_name": society["name"],
                    "expected_amount": prop_in.expected_amount,
                },
            )

            await _notify_admin_15day_pending(db, doc)

            return property_doc_to_response(doc)
        except DuplicateKeyError:
            if attempt == max_retries - 1:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to generate a unique Property ID after several retries.",
                )
            continue


@router.get("/{property_id}", response_model=PropertyResponse)
async def get_property(
    property_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Retrieve full details of a single property record."""
    db = get_database()
    doc = await db.properties.find_one({"property_id": property_id.upper()})
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Property '{property_id}' not found.",
        )
    is_fe = (current_user.get("role") or "").lower() == "field_executive"
    return property_doc_to_response(doc, mask_owner_mobile=is_fe)


class PropertyNoteCreate(BaseModel):
    notes: str
    category: Optional[str] = "Owner Follow-up"
    scheduled_call_at: Optional[datetime] = None


@router.post("/{property_id}/notes", response_model=PropertyResponse, summary="Log owner follow-up or property remark")
async def add_property_note(
    property_id: str,
    payload: PropertyNoteCreate,
    current_user: dict = Depends(get_current_user),
):
    """Log an owner conversation remark and optionally register a callback in the executive agenda."""
    db = get_database()
    existing = await db.properties.find_one({"property_id": property_id.upper()})
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Property '{property_id}' not found.",
        )

    now = datetime.now(timezone.utc)
    ist_now = now.astimezone(timezone(timedelta(hours=5, minutes=30)))
    date_str = ist_now.strftime("%d %b %Y, %I:%M %p")
    author_name = current_user.get("full_name", "Staff")
    cat = (payload.category or "").strip()
    skip_cat = cat.lower() in ("", "owner call", "owner follow-up")
    prefix = f"[{date_str} • {author_name}]: {payload.notes.strip()}" if skip_cat else f"[{date_str} • {author_name} ({cat})]: {payload.notes.strip()}"

    existing_notes = (existing.get("notes") or "").strip()
    new_notes = f"{prefix}\n\n{existing_notes}".strip() if existing_notes else prefix

    await db.properties.update_one(
        {"property_id": property_id.upper()},
        {"$set": {"notes": new_notes, "updated_at": now, "updated_by": str(current_user["_id"])}},
    )

    # Mark any previous pending owner follow-up reminders for this property as completed & log if overdue
    prior_query = {
        "status": {"$in": ["scheduled", "due", "missed"]},
        "$or": [
            {"property_id": property_id.upper()},
            {"enquiry_id": property_id.upper()},
            {"customer_id": f"OWNER-{property_id.upper()}"},
        ],
    }
    prior_scheduled = await db.followups.find(prior_query).to_list(length=50)
    if prior_scheduled:
        await db.followups.update_many(
            prior_query,
            {"$set": {"status": "completed", "completed_at": now, "updated_at": now}},
        )
        for p_doc in prior_scheduled:
            p_sched = ensure_utc(p_doc.get("scheduled_at"))
            was_overdue = bool(p_sched and p_sched < now)
            await log_activity(
                db=db,
                event_type="followup.overdue_completed" if was_overdue else "followup.reminder_completed",
                entity_type="property",
                entity_id=property_id.upper(),
                actor_id=str(current_user["_id"]),
                actor_name=author_name,
                actor_role=current_user.get("role", "executive"),
                details={
                    "followup_id": p_doc.get("followup_id"),
                    "due_at": p_sched.isoformat() if p_sched else None,
                    "completed_at": now.isoformat(),
                    "notes": payload.notes.strip(),
                    "was_overdue": was_overdue,
                },
            )

    # If an owner callback was scheduled, register it directly in followups agenda!
    if payload.scheduled_call_at:
        from backend.app.services.sequence_service import generate_followup_id
        fu_id = await generate_followup_id(db)
        fu_doc = {
            "followup_id": fu_id,
            "entity_type": "property",
            "property_id": property_id.upper(),
            "property_label": existing.get("display_prop_id") or f"{existing.get('society_name', '')} ({property_id.upper()})",
            "customer_id": f"OWNER-{property_id.upper()}",
            "customer_name": f"Owner: {existing.get('owner_name', 'Property Owner')}",
            "customer_phone": existing.get("owner_phone", ""),
            "enquiry_id": property_id.upper(),
            "enquiry_requirement": f"Inventory #{property_id.upper()} ({existing.get('society_name', '')})",
            "scheduled_date": payload.scheduled_call_at,
            "scheduled_at": payload.scheduled_call_at,
            "responsible_employee": str(current_user["_id"]),
            "responsible_name": author_name,
            "notes": payload.notes.strip() if skip_cat else f"[{cat}] {payload.notes.strip()}",
            "status": "scheduled",
            "outcome": "Owner Follow-up",
            "created_by": str(current_user["_id"]),
            "created_at": now,
            "updated_at": now,
        }
        await db.followups.insert_one(fu_doc)

    await log_activity(
        db=db,
        event_type="property.note_added",
        entity_type="property",
        entity_id=property_id.upper(),
        actor_id=str(current_user["_id"]),
        actor_name=author_name,
        actor_role=current_user.get("role", "executive"),
        details={
            "category": payload.category,
            "notes": payload.notes.strip(),
            "scheduled_call_at": payload.scheduled_call_at.isoformat() if payload.scheduled_call_at else None,
        },
    )

    updated = await db.properties.find_one({"property_id": property_id.upper()})
    return property_doc_to_response(updated)


@router.patch("/{property_id}/notes/{note_index}", response_model=PropertyResponse)
async def edit_property_note(
    property_id: str,
    note_index: int,
    payload: PropertyNoteCreate,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """Edit an existing Owner Follow-up note entry by index (Admin / Super Admin only)."""
    db = get_database()
    existing = await db.properties.find_one({"property_id": property_id.upper()})
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Property '{property_id}' not found.",
        )

    raw_notes = str(existing.get("notes") or "")
    lines = [ln.strip() for ln in re.split(r"\n+", raw_notes) if ln.strip()]
    note_line_indices = [i for i, ln in enumerate(lines) if re.match(r"^\[([^\]]+)\]:\s*(.+)$", ln)]
    if note_index < 0 or note_index >= len(note_line_indices):
        raise HTTPException(status_code=404, detail="Follow-up note not found.")

    target_line_idx = note_line_indices[note_index]
    m = re.match(r"^\[([^\]]+)\]:\s*(.+)$", lines[target_line_idx])
    raw_header = m.group(1) if m else ""
    clean_header = re.sub(r"\s*\([^)]+\)\s*$", "", raw_header).strip()
    if not clean_header:
        ist_now = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=5, minutes=30)))
        clean_header = f"{ist_now.strftime('%d %b %Y, %I:%M %p')} • {current_user.get('full_name', 'Staff')}"

    cat = (payload.category or "").strip()
    skip_cat = cat.lower() in ("", "owner call", "owner follow-up")
    lines[target_line_idx] = (
        f"[{clean_header}]: {payload.notes.strip()}"
        if skip_cat
        else f"[{clean_header} ({cat})]: {payload.notes.strip()}"
    )

    now = datetime.now(timezone.utc)
    new_notes = "\n\n".join(lines)
    await db.properties.update_one(
        {"property_id": property_id.upper()},
        {"$set": {"notes": new_notes, "updated_at": now, "updated_by": str(current_user["_id"])}},
    )

    if payload.scheduled_call_at:
        active_rem = await db.followups.find_one({
            "status": {"$in": ["scheduled", "due"]},
            "$or": [
                {"property_id": property_id.upper()},
                {"enquiry_id": property_id.upper()},
                {"customer_id": f"OWNER-{property_id.upper()}"},
            ],
        })
        rem_notes = payload.notes.strip() if skip_cat else f"[{cat}] {payload.notes.strip()}"
        if active_rem:
            await db.followups.update_one(
                {"_id": active_rem["_id"]},
                {"$set": {"scheduled_at": payload.scheduled_call_at, "scheduled_date": payload.scheduled_call_at, "notes": rem_notes, "updated_at": now}},
            )
        else:
            from backend.app.services.sequence_service import generate_followup_id
            fu_id = await generate_followup_id(db)
            author_name = current_user.get("full_name", "Staff")
            await db.followups.insert_one({
                "followup_id": fu_id,
                "entity_type": "property",
                "property_id": property_id.upper(),
                "property_label": existing.get("display_prop_id") or f"{existing.get('society_name', '')} ({property_id.upper()})",
                "customer_id": f"OWNER-{property_id.upper()}",
                "customer_name": f"Owner: {existing.get('owner_name', 'Property Owner')}",
                "customer_phone": existing.get("owner_phone", ""),
                "enquiry_id": property_id.upper(),
                "enquiry_requirement": f"Inventory #{property_id.upper()} ({existing.get('society_name', '')})",
                "scheduled_date": payload.scheduled_call_at,
                "scheduled_at": payload.scheduled_call_at,
                "responsible_employee": str(current_user["_id"]),
                "responsible_name": author_name,
                "notes": rem_notes,
                "status": "scheduled",
                "outcome": "Owner Follow-up",
                "created_by": str(current_user["_id"]),
                "created_at": now,
                "updated_at": now,
            })

    await log_activity(
        db=db,
        event_type="property.note_updated",
        entity_type="property",
        entity_id=property_id.upper(),
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", "Staff"),
        actor_role=current_user.get("role", "admin"),
        details={"note_index": note_index, "category": payload.category, "notes": payload.notes.strip()},
    )
    updated = await db.properties.find_one({"property_id": property_id.upper()})
    return property_doc_to_response(updated)


@router.patch("/{property_id}", response_model=PropertyResponse)
async def update_property(
    property_id: str,
    prop_update: PropertyUpdate,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """Update existing property record (Admin / Super Admin only). Logs exact changed fields."""
    db = get_database()
    existing = await db.properties.find_one({"property_id": property_id.upper()})
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Property '{property_id}' not found.",
        )

    update_fields = prop_update.model_dump(exclude_unset=True)
    if not update_fields:
        return property_doc_to_response(existing)

    # If society is being changed, verify society existence and update society_name
    if "society_id" in update_fields:
        soc_query = {"society_id": update_fields["society_id"]}
        if ObjectId.is_valid(update_fields["society_id"]):
            soc_query = {"$or": [{"society_id": update_fields["society_id"]}, {"_id": ObjectId(update_fields["society_id"])}]}
        soc = await db.societies.find_one(soc_query)
        if not soc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Society with ID '{update_fields['society_id']}' does not exist.",
            )
        update_fields["society_name"] = soc["name"]
        update_fields["society_id"] = soc["society_id"]

    if "owner_phone" in update_fields:
        update_fields["owner_phone_normalized"] = normalize_phone(update_fields["owner_phone"])
    if "agent_phone" in update_fields:
        update_fields["agent_phone_normalized"] = normalize_phone(update_fields["agent_phone"])

    now = datetime.now(timezone.utc)
    eff_plan = update_fields.get("policy_plan", existing.get("policy_plan"))
    eff_signed = update_fields.get("policy_agreement_signed", existing.get("policy_agreement_signed"))
    if eff_plan == "15_days" and eff_signed:
        update_fields["priority_status"] = "top_priority"

    update_fields["updated_at"] = now
    update_fields["updated_by"] = str(current_user["_id"])

    await db.properties.update_one(
        {"property_id": property_id.upper()},
        {"$set": update_fields},
    )
    if "location" in update_fields:
        await _ensure_location_in_master_data(db, update_fields["location"], str(current_user["_id"]))

    updated_doc = await db.properties.find_one({"property_id": property_id.upper()})

    changed_summary = {}
    for k, new_val in update_fields.items():
        if k not in ("updated_at", "updated_by"):
            old_val = existing.get(k)
            if old_val != new_val:
                changed_summary[k] = {"from": str(old_val) if old_val is not None else None, "to": str(new_val) if new_val is not None else None}

    await log_activity(
        db=db,
        event_type="property.updated",
        entity_type="property",
        entity_id=property_id.upper(),
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={
            "updated_fields": list(changed_summary.keys()) or list(update_fields.keys()),
            "changes": changed_summary,
            "edited_after_approval": bool(existing.get("is_verified", False)),
            "society_name": updated_doc.get("society_name"),
        },
    )

    if any(k.startswith("policy_") or k == "priority_status" for k in update_fields.keys()):
        await log_activity(
            db=db,
            event_type="policy.updated",
            entity_type="property",
            entity_id=property_id.upper(),
            actor_id=str(current_user["_id"]),
            actor_name=current_user.get("full_name", ""),
            actor_role=current_user.get("role", ""),
            details={
                "property_id": property_id.upper(),
                "society_name": updated_doc.get("society_name"),
                "policy_plan": updated_doc.get("policy_plan"),
                "policy_agreement_signed": updated_doc.get("policy_agreement_signed"),
                "policy_token_amount": updated_doc.get("policy_token_amount"),
                "policy_token_status": updated_doc.get("policy_token_status"),
            },
        )

    return property_doc_to_response(updated_doc)


@router.patch("/{property_id}/mobile-visibility", response_model=PropertyResponse, summary="Admin toggles Owner mobile visibility for Field Staff")
async def update_property_mobile_visibility(
    property_id: str,
    payload: dict,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    existing = await get_property_doc(db, property_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Property '{property_id}' not found.")

    allow_val = bool(payload.get("allow_owner_mobile", True))
    now = datetime.now(timezone.utc)
    await db.properties.update_one(
        {"property_id": existing["property_id"]},
        {"$set": {"allow_owner_mobile": allow_val, "updated_at": now, "updated_by": str(current_user["_id"])}},
    )
    updated = await db.properties.find_one({"property_id": existing["property_id"]})
    actor_name = current_user.get("full_name") or current_user.get("email") or "Admin"
    await log_activity(
        db=db,
        event_type="property.mobile_visibility_updated",
        entity_type="property",
        entity_id=existing["property_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=current_user.get("role", "admin"),
        details={"allow_owner_mobile": allow_val, "message": f"Owner mobile visibility set to {allow_val} by {actor_name}"},
    )
    return property_doc_to_response(updated)


@router.post("/{property_id}/verify", response_model=PropertyResponse, summary="Verify & approve property (Admin / Super Admin)")
async def verify_property(
    property_id: str,
    payload: dict = {},
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    existing = await get_property_doc(db, property_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Property '{property_id}' not found.")

    now = datetime.now(timezone.utc)
    pid = existing["property_id"]
    is_verified = bool(payload.get("is_verified", True))
    live_video = payload.get("live_video_recorded", existing.get("live_video_recorded", False))

    await db.properties.update_one(
        {"property_id": pid},
        {
            "$set": {
                "is_verified": is_verified,
                "live_video_recorded": bool(live_video),
                "verified_by": str(current_user["_id"]) if is_verified else None,
                "verified_by_name": current_user.get("full_name", "") if is_verified else None,
                "verified_at": now if is_verified else None,
                "updated_at": now,
                "updated_by": str(current_user["_id"]),
            }
        },
    )
    updated_doc = await db.properties.find_one({"property_id": pid})

    await log_activity(
        db=db,
        event_type="property.verified" if is_verified else "property.unverified",
        entity_type="property",
        entity_id=pid,
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={
            "property_id": pid,
            "society_name": existing.get("society_name"),
            "live_video_recorded": bool(live_video),
            "images_count": len(existing.get("property_images", [])),
        },
    )
    return property_doc_to_response(updated_doc)


@router.get("/{property_id}/timeline", summary="Complete chronological activity log for a property", dependencies=[Depends(require_trial_blocked("Activity History"))])
async def get_property_timeline(
    property_id: str,
    current_user: dict = Depends(get_current_user),
):
    db = get_database()
    doc = await get_property_doc(db, property_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Property '{property_id}' not found.")
    pid = doc["property_id"]

    # Collect all activity events for this property + linked visits, follow-ups, notes & meetings
    events = []
    has_created_event = False
    act_cursor = db.activity_events.find({
        "entity_type": "property",
        "entity_id": pid,
        "event_type": {"$nin": ["property.viewed", "enquiry.viewed"]},
    }).sort("created_at", -1).limit(100)
    for a in await act_cursor.to_list(length=100):
        ev_type = a.get("event_type", "property.activity")
        if ev_type == "property.created":
            has_created_event = True
        ts = ensure_utc(a.get("created_at"))
        det = a.get("details") or {}
        simple_title = (
            "Inventory Added" if ev_type == "property.created"
            else "Inventory Updated" if ev_type == "property.updated"
            else "Property Verified" if ev_type == "property.verified"
            else "Verification Updated" if ev_type == "property.verification_updated"
            else "Verification Reverted by Admin" if ev_type == "property.verification_reverted"
            else "15-Day Policy Updated" if ev_type.startswith("policy.")
            else "Owner Note Added" if ev_type == "property.note_added"
            else ev_type.replace(".", " — ").replace("_", " ").title()
        )
        events.append({
            "id": str(a["_id"]),
            "event_type": ev_type,
            "title": simple_title,
            "actor_name": a.get("actor_name") or a.get("actor_role", "System"),
            "actor_role": a.get("actor_role", "system"),
            "details": det,
            "timestamp": ts.isoformat() if ts else None,
        })

    if not has_created_event and doc.get("created_at"):
        ts = ensure_utc(doc.get("created_at"))
        events.append({
            "id": f"prop-created-{pid}",
            "event_type": "property.created",
            "title": "Inventory Added",
            "actor_name": doc.get("created_by_name") or "Admin",
            "actor_role": "admin",
            "details": {"message": f"Added {doc.get('property_type', 'property')} in {doc.get('society_name') or doc.get('location') or pid}" + (f" (Floor: {doc.get('floor')})" if doc.get("floor") else "")},
            "timestamp": ts.isoformat() if ts else None,
        })

    # Include saved owner/property notes if present
    if doc.get("notes"):
        ts = ensure_utc(doc.get("updated_at") or doc.get("created_at"))
        events.append({
            "id": f"prop-notes-{pid}",
            "event_type": "property.notes",
            "title": "Property & Owner Notes",
            "actor_name": doc.get("created_by_name") or "Staff",
            "actor_role": "staff",
            "details": {"message": str(doc.get("notes"))},
            "timestamp": ts.isoformat() if ts else None,
        })

    # Include all follow-ups linked to this property (customer or owner callbacks)
    fu_cursor = db.followups.find({
        "$or": [{"property_id": pid}, {"customer_id": f"OWNER-{pid}"}]
    }).sort("created_at", -1).limit(50)
    for f in await fu_cursor.to_list(length=50):
        ts = ensure_utc(f.get("completed_at") or f.get("scheduled_at") or f.get("created_at"))
        fu_status = str(f.get("status") or "scheduled").replace("_", " ").title()
        cust_label = f.get("customer_name") or "Owner"
        fu_msg = f"Follow-up ({fu_status}) with {cust_label}"
        if f.get("remarks") or f.get("notes"):
            fu_msg += f" — {f.get('remarks') or f.get('notes')}"
        events.append({
            "id": f"followup-{f['_id']}",
            "event_type": f"followup.{f.get('status', 'scheduled')}",
            "title": f"Follow-Up ({fu_status})",
            "actor_name": f.get("responsible_name") or f.get("created_by_name") or "Staff",
            "actor_role": "executive",
            "details": {"message": fu_msg, "notes": f.get("remarks") or f.get("notes")},
            "timestamp": ts.isoformat() if ts else None,
        })

    # Include all visits & customers scheduled for this property
    v_cursor = db.visits.find({"property_id": pid}).sort("scheduled_at", -1).limit(50)
    for v in await v_cursor.to_list(length=50):
        ts = ensure_utc(v.get("scheduled_at") or v.get("created_at"))
        cust = v.get("customer_name") or v.get("enquiry_id") or "Customer"
        v_status = str(v.get("status") or "scheduled").replace("_", " ").title()
        msg_parts = [f"Visit for {cust} ({v_status})"]
        if v.get("outcome"):
            msg_parts.append(f"Outcome: {v['outcome']}")
        if v.get("remarks"):
            msg_parts.append(f"Notes: {v['remarks']}")
        if v.get("reschedule_reason"):
            msg_parts.append(f"Reschedule Reason: {v['reschedule_reason']}")
        events.append({
            "id": f"visit-{v['_id']}",
            "event_type": f"visit.{v.get('status', 'scheduled')}",
            "title": f"Site Visit — {cust} ({v_status})",
            "actor_name": v.get("assigned_to_name") or v.get("assigned_name") or v.get("scheduled_by_name") or v.get("created_by_name") or "Staff",
            "actor_role": "field_executive",
            "details": {
                "visit_id": v.get("visit_id"),
                "customer_name": cust,
                "status": v.get("status"),
                "outcome": v.get("outcome"),
                "remarks": v.get("remarks"),
                "reschedule_reason": v.get("reschedule_reason"),
                "message": " • ".join(msg_parts),
            },
            "timestamp": ts.isoformat() if ts else None,
        })

    m_cursor = db.meetings.find({"property_id": pid}).sort("scheduled_at", -1).limit(50)
    for m in await m_cursor.to_list(length=50):
        ts = ensure_utc(m.get("scheduled_at") or m.get("created_at"))
        cust = m.get("customer_name") or m.get("enquiry_id") or "Customer"
        m_status = str(m.get("status") or "scheduled").replace("_", " ").title()
        events.append({
            "id": f"meeting-{m['_id']}",
            "event_type": f"meeting.{m.get('status', 'scheduled')}",
            "title": f"Meeting — {cust} ({m_status})",
            "actor_name": m.get("completed_by_name") or m.get("responsible_user_name") or m.get("scheduled_by_name") or "Executive",
            "actor_role": "executive",
            "details": {
                "meeting_id": m.get("id") or m.get("meeting_id"),
                "customer_name": cust,
                "status": m.get("status"),
                "notes": m.get("notes") or m.get("field_notes"),
                "failure_reason": m.get("outcome_reason") or m.get("failure_reason"),
                "message": f"Meeting with {cust} ({m_status})" + (f" — {m.get('notes') or m.get('field_notes')}" if (m.get("notes") or m.get("field_notes")) else ""),
            },
            "timestamp": ts.isoformat() if ts else None,
        })

    events.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    return {"property_id": pid, "events": events}


@router.post("/{property_id}/archive", response_model=PropertyResponse)
async def archive_property(
    property_id: str,
    reason: Optional[str] = Query(None, description="Optional reason for marking property unavailable/archived"),
    current_user: dict = Depends(get_current_user),
):
    """PRD REQ-PROP-04: Archive property record. Retains history and remains searchable under archive filter."""
    db = get_database()
    existing = await db.properties.find_one({"property_id": property_id.upper()})
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Property '{property_id}' not found.",
        )

    now = datetime.now(timezone.utc)
    update_set = {
        "status": "archived",
        "archived_at": now,
        "archived_by": str(current_user["_id"]),
        "updated_at": now,
        "updated_by": str(current_user["_id"]),
    }
    if reason and reason.strip():
        update_set["unavailable_reason"] = reason.strip()

    await db.properties.update_one(
        {"property_id": property_id.upper()},
        {"$set": update_set},
    )

    updated_doc = await db.properties.find_one({"property_id": property_id.upper()})

    await log_activity(
        db=db,
        event_type="property.archived",
        entity_type="property",
        entity_id=property_id.upper(),
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={"previous_status": existing.get("status"), "reason": reason.strip() if reason else None},
    )

    return property_doc_to_response(updated_doc)


@router.post("/{property_id}/unarchive", response_model=PropertyResponse)
async def unarchive_property(
    property_id: str,
    current_user: dict = Depends(get_current_user),
):
    """PRD REQ-PROP-05: Restore archived property back to available status."""
    db = get_database()
    existing = await db.properties.find_one({"property_id": property_id.upper()})
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Property '{property_id}' not found.",
        )

    now = datetime.now(timezone.utc)
    await db.properties.update_one(
        {"property_id": property_id.upper()},
        {
            "$set": {
                "status": "available",
                "archived_at": None,
                "archived_by": None,
                "updated_at": now,
                "updated_by": str(current_user["_id"]),
            }
        },
    )

    updated_doc = await db.properties.find_one({"property_id": property_id.upper()})

    await log_activity(
        db=db,
        event_type="property.unarchived",
        entity_type="property",
        entity_id=property_id.upper(),
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={"restored_status": "available"},
    )

    return property_doc_to_response(updated_doc)


@router.post("/{property_id}/verification-media", response_model=PropertyResponse, summary="Upload verification photos/video proof")
async def upload_verification_media(
    property_id: str,
    payload: dict,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    db = get_database()
    existing = await get_property_doc(db, property_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Property '{property_id}' not found.")

    photos = [str(p).strip() for p in (payload.get("photos") or []) if str(p).strip()]
    video_url = str(payload.get("video_url") or "").strip()
    if not photos and not video_url:
        raise HTTPException(status_code=400, detail="Please collect both property photos and the property video before marking this property as verified.")

    now = datetime.now(timezone.utc)
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    merged_images = list(dict.fromkeys([*(existing.get("property_images") or []), *photos]))
    merged_media = list(existing.get("verification_media") or [])
    for p in photos:
        merged_media.append({"type": "photo", "url": p, "uploaded_by": actor_name, "uploaded_at": now.isoformat()})
    if video_url:
        merged_media.append({"type": "video", "url": video_url, "uploaded_by": actor_name, "uploaded_at": now.isoformat()})

    checklist = dict(existing.get("verification_checklist") or {})
    if photos:
        checklist["photos_collected"] = {"checked": True, "by_name": actor_name, "at": now.isoformat()}
    if video_url:
        checklist["video_collected"] = {"checked": True, "by_name": actor_name, "at": now.isoformat()}

    set_fields: dict = {
        "property_images": merged_images,
        "verification_media": merged_media,
        "verification_checklist": checklist,
        "updated_at": now,
        "updated_by": actor_id,
    }
    if video_url:
        set_fields["live_video_recorded"] = True
        set_fields["live_video_url"] = video_url

    await db.properties.update_one({"property_id": existing["property_id"]}, {"$set": set_fields})
    updated = await db.properties.find_one({"property_id": existing["property_id"]})

    await log_activity(
        db=db,
        event_type="property.verification_media_uploaded",
        entity_type="property",
        entity_id=existing["property_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={
            "photos_added": len(photos),
            "video_added": bool(video_url),
            "message": f"Uploaded {len(photos)} verification photo(s)" + (" + live video" if video_url else ""),
        },
    )
    return property_doc_to_response(updated)


@router.post("/{property_id}/revert-verification", response_model=PropertyResponse, summary="Admin reverts property verification")
async def revert_property_verification(
    property_id: str,
    payload: dict = {},
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    existing = await get_property_doc(db, property_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Property '{property_id}' not found.")

    reason = str(payload.get("reason") or "").strip()
    if len(reason) < 3:
        raise HTTPException(status_code=400, detail="Please enter a reason to revert verification.")

    now = datetime.now(timezone.utc)
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "Admin"
    prev_verifier_id = existing.get("verified_by")

    checklist = dict(existing.get("verification_checklist") or {})
    for k in list(checklist.keys()):
        if isinstance(checklist[k], dict):
            checklist[k] = {**checklist[k], "checked": False, "reverted_by": actor_name, "reverted_at": now.isoformat()}

    await db.properties.update_one(
        {"property_id": existing["property_id"]},
        {
            "$set": {
                "is_verified": False,
                "verified_by": None,
                "verified_by_name": None,
                "verified_at": None,
                "verification_checklist": checklist,
                "verification_revert_reason": reason,
                "updated_at": now,
                "updated_by": actor_id,
            }
        },
    )
    updated = await db.properties.find_one({"property_id": existing["property_id"]})

    await log_activity(
        db=db,
        event_type="property.verification_reverted",
        entity_type="property",
        entity_id=existing["property_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=current_user.get("role", "admin"),
        details={"reason": reason, "message": f"Verification reverted by {actor_name}: {reason}"},
    )
    if prev_verifier_id and str(prev_verifier_id) != actor_id:
        await create_in_app_notification(
            db=db,
            user_id=str(prev_verifier_id),
            title=f"Verification Reverted: {existing['property_id']}",
            body=f"{actor_name} reverted verification on {existing.get('society_name') or existing['property_id']}. Reason: {reason}",
            notification_type="verification_reverted",
            entity_type="property",
            entity_id=existing["property_id"],
        )
    return property_doc_to_response(updated)


@router.post("/{property_id}/verify-checklist", response_model=PropertyResponse)
async def update_verification_checklist(
    property_id: str,
    payload: dict,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    """Admin, Super Admin, or Executive updates Verification Checklist with optional Drive/YouTube/Instagram links."""
    db = get_database()
    existing = await db.properties.find_one({"property_id": property_id.upper()})
    if not existing:
        raise HTTPException(status_code=404, detail=f"Property '{property_id}' not found.")

    now = datetime.now(timezone.utc)
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    # Optional Drive / YouTube / Instagram links (validate URL format only when non-empty)
    v_links = dict(existing.get("verification_links") or {})
    link_labels = {
        "drive_link": "Google Drive link",
        "youtube_link": "YouTube link",
        "instagram_link": "Instagram video link",
    }
    for lk, label in link_labels.items():
        if lk in payload:
            raw_val = str(payload.get(lk) or "").strip()
            if raw_val:
                if not re.match(r"^https?://[^\s]+$", raw_val, re.IGNORECASE):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Please enter a valid URL starting with http:// or https:// for {label}.",
                    )
                v_links[lk] = raw_val
            else:
                v_links.pop(lk, None)

    checklist = dict(existing.get("verification_checklist") or {})
    all_keys = ["photos_collected", "video_collected", "posted_listed"]
    required_keys = ["photos_collected", "video_collected"]
    changed = []
    for k in all_keys:
        if k in payload:
            checked = bool(payload[k])
            checklist[k] = {
                "checked": checked,
                "by_name": actor_name,
                "at": now.isoformat(),
            }
            changed.append(f"{k}={'Yes' if checked else 'No'}")

    all_done = all(bool((checklist.get(k) or {}).get("checked")) for k in required_keys)

    set_fields: dict = {
        "verification_checklist": checklist,
        "verification_links": v_links,
        "updated_at": now,
        "updated_by": str(current_user["_id"]),
    }
    if all_done:
        set_fields["is_verified"] = True
        set_fields["verified_by"] = str(current_user["_id"])
        set_fields["verified_by_name"] = actor_name
        set_fields["verified_at"] = now
    elif any(k in payload for k in ["photos_collected", "video_collected"]):
        set_fields["is_verified"] = False

    await db.properties.update_one({"property_id": existing["property_id"]}, {"$set": set_fields})
    updated = await db.properties.find_one({"property_id": existing["property_id"]})

    links_summary = ", ".join(f"{k.replace('_link', '')}: {v}" for k, v in v_links.items() if v)
    event_name = (
        "policy.updated"
        if ("posted_listed" in payload and existing.get("policy_plan") == "15_days")
        else ("property.verified" if all_done else "property.verification_updated")
    )
    await log_activity(
        db=db,
        event_type=event_name,
        entity_type="property",
        entity_id=existing["property_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=actor_role,
        details={
            "checklist_updates": changed,
            "is_verified": all_done,
            "verification_links": v_links,
            "message": f"Verification updated by {actor_name} ({', '.join(changed)})" + (f" • Links: {links_summary}" if links_summary else ""),
        },
    )
    if all_done and (not existing.get("is_verified") or actor_role == "executive"):
        await broadcast_notification(
            db=db,
            target_roles=["super_admin", "admin"],
            title=f"Property {existing['property_id']} Verified by {actor_name}",
            body=f"{actor_name} verified {existing.get('society_name') or existing['property_id']}." + (f" Links: {links_summary}" if links_summary else ""),
            notification_type="property_verified",
            entity_type="property",
            entity_id=existing["property_id"],
        )
    await _notify_admin_15day_pending(db, updated)
    return property_doc_to_response(updated)


@router.patch("/{property_id}/policy", response_model=PropertyResponse)
async def update_property_policy(
    property_id: str,
    payload: dict,
    current_user: dict = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    """Allow both Admin and Executive to update 15-Day Policy plan & agreement status."""
    db = get_database()
    existing = await get_property_doc(db, property_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Property '{property_id}' not found.")

    plan = str(payload.get("policy_plan") or ("15_days" if payload.get("enabled") else "none")).strip()
    if plan not in ("none", "7_days", "15_days"):
        raise HTTPException(status_code=400, detail="Invalid policy plan.")
    signed = bool(payload.get("policy_agreement_signed", existing.get("policy_agreement_signed", False)))
    if plan != "15_days":
        signed = False

    now = datetime.now(timezone.utc)
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    set_fields: dict = {
        "policy_plan": plan,
        "policy_agreement_signed": signed,
        "priority_status": "top_priority" if (plan == "15_days" and signed) else "normal",
        "updated_at": now,
        "updated_by": str(current_user["_id"]),
    }
    if plan == "15_days" and not existing.get("policy_start_date"):
        set_fields["policy_start_date"] = now

    await db.properties.update_one({"property_id": existing["property_id"]}, {"$set": set_fields})
    updated = await db.properties.find_one({"property_id": existing["property_id"]})

    await log_activity(
        db=db,
        event_type="policy.updated",
        entity_type="property",
        entity_id=existing["property_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=actor_role,
        details={
            "policy_plan": plan,
            "policy_agreement_signed": signed,
            "message": f"{actor_name} updated 15-Day Policy to {'Active' if plan == '15_days' else 'Off'}" + (" (Agreement Signed)" if signed else ""),
        },
    )
    await _notify_admin_15day_pending(db, updated)
    return property_doc_to_response(updated)


@router.delete("/{property_id}", status_code=status.HTTP_200_OK)
async def delete_property(
    property_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    """
    Super Admin and Admin can permanently delete property records (logged in Audit Log).
    """
    db = get_database()
    existing = await db.properties.find_one({"property_id": property_id.upper()})
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Property '{property_id}' not found.",
        )

    pid = property_id.upper()
    linked_visits = await db.visits.find({"property_id": pid}, {"visit_id": 1}).to_list(length=500)
    deleted_visit_ids = [v["visit_id"] for v in linked_visits if v.get("visit_id")]

    await db.properties.delete_one({"property_id": pid})
    visits_del = await db.visits.delete_many({"property_id": pid})
    followups_del = await db.followups.delete_many({"property_id": pid})

    await log_activity(
        db=db,
        event_type="property.deleted",
        entity_type="property",
        entity_id=pid,
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name", ""),
        actor_role=current_user.get("role", ""),
        details={
            "deleted_property_id": pid,
            "society_name": existing.get("society_name"),
            "property_type": existing.get("property_type"),
            "location": existing.get("location"),
            "deleted_visit_ids": deleted_visit_ids,
            "deleted_visits_count": visits_del.deleted_count,
            "deleted_followups_count": followups_del.deleted_count,
        },
    )

    return {"detail": f"Property '{property_id.upper()}' permanently deleted by Super Admin."}
