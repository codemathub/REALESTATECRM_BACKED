import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.app.core.database import get_database
from backend.app.core.datetime_utils import ensure_utc
from backend.app.core.deps import get_current_user, require_roles
from backend.app.schemas.deal import (
    DealAbortDecision,
    DealAbortRequest,
    DealChecklistUpdateRequest,
    DealListResponse,
    DealResponse,
    DealVoidTenureRequest,
)
from backend.app.services.notification_service import broadcast_notification, create_in_app_notification
from backend.app.services.property_service import log_activity
from backend.app.services.sequence_service import generate_enquiry_id

router = APIRouter()


def serialize_deal(doc: Dict[str, Any]) -> DealResponse:
    return DealResponse(
        id=str(doc["_id"]),
        deal_id=doc["deal_id"],
        enquiry_id=doc["enquiry_id"],
        customer_id=doc.get("customer_id"),
        customer_name=doc.get("customer_name", "Customer"),
        customer_phone=doc.get("customer_phone"),
        property_id=doc["property_id"],
        property_society=doc.get("property_society"),
        property_location=doc.get("property_location"),
        property_bhk=doc.get("property_bhk"),
        transaction_type=doc.get("transaction_type", "rent"),
        conversion_type=doc.get("conversion_type", "direct_property"),
        external_property_info=doc.get("external_property_info"),
        deal_stage=doc.get("deal_stage", "closed"),
        deal_amount=float(doc.get("deal_amount", 0.0)),
        owner_ask=doc.get("owner_ask"),
        customer_says=doc.get("customer_says"),
        final_price=doc.get("final_price"),
        payment_mode=doc.get("payment_mode", "token"),
        moving_charges=doc.get("moving_charges"),
        doc_charges=doc.get("doc_charges"),
        final_commission=doc.get("final_commission"),
        balance_left=doc.get("balance_left"),
        receipt_generated_at=ensure_utc(doc["receipt_generated_at"]) if doc.get("receipt_generated_at") else None,
        receipt_shared_at=ensure_utc(doc["receipt_shared_at"]) if doc.get("receipt_shared_at") else None,
        broker_other_details=doc.get("broker_other_details"),
        deal_date=ensure_utc(doc.get("deal_date")) or ensure_utc(doc["created_at"]),
        token_amount=doc.get("token_amount"),
        token_date=ensure_utc(doc["token_date"]) if doc.get("token_date") else None,
        final_payment_amount=doc.get("final_payment_amount"),
        final_payment_date=ensure_utc(doc["final_payment_date"]) if doc.get("final_payment_date") else None,
        token_checklist=doc.get("token_checklist") or {"token_received": False, "token_receipt_shared": False},
        doc_checklist=doc.get("doc_checklist") or {
            "aadhaar_first_party": False,
            "aadhaar_second_party": False,
            "passport_photo_owner": False,
            "passport_photo_client": False,
            "rent_agreement_signed": False,
            "police_verification": False,
            "pan_first_party": False,
            "pan_second_party": False,
            "family_photo_client": False,
        },
        first_party_name=doc.get("first_party_name"),
        first_party_phone=doc.get("first_party_phone"),
        second_party_name=doc.get("second_party_name"),
        second_party_phone=doc.get("second_party_phone"),
        tenure_months=doc.get("tenure_months"),
        lock_in_months=doc.get("lock_in_months"),
        agreement_start_date=ensure_utc(doc["agreement_start_date"]) if doc.get("agreement_start_date") else None,
        agreement_details=doc.get("agreement_details"),
        void_reason=doc.get("void_reason"),
        void_type=doc.get("void_type"),
        abort_request_status=doc.get("abort_request_status"),
        abort_request_reason=doc.get("abort_request_reason"),
        voided_at=ensure_utc(doc["voided_at"]) if doc.get("voided_at") else None,
        responsible_executive_id=doc.get("responsible_executive_id", ""),
        responsible_executive_name=doc.get("responsible_executive_name", "Staff"),
        final_remarks=doc.get("final_remarks"),
        created_at=ensure_utc(doc["created_at"]),
        updated_at=ensure_utc(doc.get("updated_at")) if doc.get("updated_at") else None,
    )


@router.get("", response_model=DealListResponse)
async def list_deals(
    stage: Optional[str] = Query(None, description="closing | closed | voided"),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    db = get_database()
    role = current_user.get("role", "executive")
    if role == "field_executive":
        return DealListResponse(items=[], total=0, page=page, limit=limit, pages=1)

    query: Dict[str, Any] = {}
    if role == "executive":
        query["responsible_executive_id"] = str(current_user["_id"])
    if stage:
        if stage == "closed":
            # Include legacy deals without deal_stage field
            query["$or"] = [{"deal_stage": "closed"}, {"deal_stage": {"$exists": False}}]
        else:
            query["deal_stage"] = stage

    if role == "executive":
        user_id_str = str(current_user["_id"])
        exec_filter = {"responsible_executive_id": user_id_str}
        if "$or" in query:
            query = {"$and": [{"$or": query["$or"]}, exec_filter]}
        else:
            query.update(exec_filter)

    if search and search.strip():
        rx = {"$regex": search.strip(), "$options": "i"}
        s_filter = {"$or": [{"deal_id": rx}, {"customer_name": rx}, {"property_id": rx}, {"property_society": rx}, {"enquiry_id": rx}]}
        query = {"$and": [query, s_filter]} if query else s_filter

    total = await db.deals.count_documents(query)
    pages = max(1, math.ceil(total / limit))
    skip = (page - 1) * limit
    docs = await db.deals.find(query).sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
    return DealListResponse(
        items=[serialize_deal(d) for d in docs],
        total=total,
        page=page,
        limit=limit,
        pages=pages,
    )


@router.patch("/{deal_id}/checklist", response_model=DealResponse)
async def update_deal_checklist(
    deal_id: str,
    payload: DealChecklistUpdateRequest,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if current_user.get("role") == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")
    if deal.get("deal_stage") in ("aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"This deal is already {deal.get('deal_stage')}.")

    now = datetime.now(timezone.utc)
    update_fields: Dict[str, Any] = {"updated_at": now}

    if payload.token_checklist is not None:
        update_fields["token_checklist"] = payload.token_checklist.model_dump()
    if payload.doc_checklist is not None:
        update_fields["doc_checklist"] = payload.doc_checklist.model_dump()

    for field in [
        "final_price",
        "payment_mode",
        "moving_charges",
        "doc_charges",
        "final_commission",
        "balance_left",
        "token_amount",
        "final_payment_amount",
        "first_party_name",
        "first_party_phone",
        "second_party_name",
        "second_party_phone",
        "tenure_months",
        "lock_in_months",
        "agreement_details",
        "final_remarks",
    ]:
        val = getattr(payload, field)
        if val is not None:
            update_fields[field] = val

    if "final_price" in update_fields:
        update_fields["deal_amount"] = update_fields["final_price"]

    for dt_field in ["token_date", "final_payment_date", "agreement_start_date", "receipt_generated_at", "receipt_shared_at"]:
        val = getattr(payload, dt_field)
        if val is not None:
            update_fields[dt_field] = ensure_utc(val)

    await db.deals.update_one({"deal_id": deal["deal_id"]}, {"$set": update_fields})
    updated = await db.deals.find_one({"deal_id": deal["deal_id"]})

    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    await log_activity(
        db=db,
        event_type="deal.checklist_updated",
        entity_type="deal",
        entity_id=deal["deal_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=current_user.get("role", "executive"),
        details={"deal_id": deal["deal_id"], "updated_keys": list(update_fields.keys())},
    )
    return serialize_deal(updated)


@router.post("/{deal_id}/finalize", response_model=DealResponse)
async def finalize_deal(
    deal_id: str,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if current_user.get("role") == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")
    if deal.get("deal_stage") in ("aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"This deal is already {deal.get('deal_stage')}.")

    if deal.get("deal_stage") == "closed":
        return serialize_deal(deal)

    if current_user.get("role") == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")
    if deal.get("deal_stage") in ("aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"This deal is already {deal.get('deal_stage')}.")

    # Guard 5a: Require full Final Price payment before finalizing to Closed Deal
    fp_val = float(deal.get("final_price") if deal.get("final_price") is not None else deal.get("deal_amount") or 0.0)
    tok_val = float(deal.get("token_amount") or 0.0)
    rem_paid_val = float(deal.get("final_payment_amount") or 0.0)
    total_paid_val = fp_val if deal.get("payment_mode") == "complete" else (tok_val + rem_paid_val)
    computed_balance = max(0.0, fp_val - total_paid_val)
    if fp_val > 0 and computed_balance > 0.01:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Remaining balance of ₹{computed_balance:,.0f} must be collected before closing this deal.",
        )

    # Guard 5b: Strictly block moving to Closed Deal unless 100% of compulsory docs are verified
    # Compulsory: Aadhaar (1st & 2nd party), Passport Photos (Owner & Client), Family Photo (Client), Rent/Sale Agreement, Police Verification
    # Optional: PAN Cards (Owner & Client)
    req_docs = [
        "aadhaar_first_party",
        "aadhaar_second_party",
        "passport_photo_owner",
        "passport_photo_client",
        "family_photo_client",
        "rent_agreement_signed",
        "police_verification",
    ]
    doc_check = deal.get("doc_checklist") or {}
    missing_docs = [k for k in req_docs if not doc_check.get(k)]
    if missing_docs:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"All 6 required documents must be uploaded/verified before closing this deal. Missing: {', '.join(missing_docs)}",
        )

    # Guard 6: For External properties, require valid Owner Name & Owner Mobile before closing & moving to Internal Rent Out
    if deal.get("property_id") and deal["property_id"] != "OTHER":
        linked_prop = await db.properties.find_one({"property_id": deal["property_id"]})
        if linked_prop and linked_prop.get("is_external"):
            o_name = str(linked_prop.get("owner_name") or "").strip()
            o_phone = str(linked_prop.get("owner_phone") or "").strip()
            if len(o_name) < 2 or len("".join(c for c in o_phone if c.isdigit())) < 10:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Please enter the Owner Name and Owner Mobile Number for this external property before closing the deal.",
                )

    now = datetime.now(timezone.utc)
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")
    prop_target_status = "rented" if deal.get("transaction_type", "rent") == "rent" else "sold"

    async def _apply_finalize(session=None):
        kw = {"session": session} if session is not None else {}
        upd = await db.deals.find_one_and_update(
            {"deal_id": deal["deal_id"], "deal_stage": "closing"},
            {"$set": {"deal_stage": "closed", "finalized_at": now, "updated_at": now}},
            return_document=True,
            **kw,
        )
        if not upd:
            raise HTTPException(status_code=409, detail="Deal already finalized or stage changed concurrently")
        await db.enquiries.update_one(
            {"enquiry_id": deal["enquiry_id"]},
            {
                "$set": {
                    "status": "deal_closed",
                    "has_active_meeting": False,
                    "active_meeting_count": 0,
                    "closed_at": now,
                    "updated_at": now,
                }
            },
            **kw,
        )
        await db.meetings.update_many(
            {
                "enquiry_id": deal["enquiry_id"],
                "property_id": deal.get("property_id"),
                "status": {"$in": ["scheduled", "confirmed", "rescheduled", "meeting_followup"]},
            },
            {"$set": {"status": "deal_closed", "updated_at": now}},
            **kw,
        )
        if deal.get("property_id") and deal["property_id"] != "OTHER":
            await db.properties.update_one(
                {"property_id": deal["property_id"]},
                {
                    "$set": {
                        "status": prop_target_status,
                        "is_external": False,
                        "closed_deal_at": now,
                        "closed_enquiry_id": deal["enquiry_id"],
                        "updated_at": now,
                        "updated_by": actor_id,
                    }
                },
                **kw,
            )
        return upd

    client = getattr(db, "client", None)
    if client is not None and hasattr(client, "start_session"):
        try:
            async with await client.start_session() as s:
                async with s.start_transaction():
                    updated = await _apply_finalize(session=s)
        except HTTPException:
            raise
        except Exception:
            # Fallback for standalone MongoDB without replica set
            updated = await _apply_finalize(session=None)
    else:
        updated = await _apply_finalize(session=None)

    final_price_val = deal.get("final_price") if deal.get("final_price") is not None else deal.get("deal_amount", 0)
    await log_activity(
        db=db,
        event_type="deal.closed",
        entity_type="deal",
        entity_id=deal["deal_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={
            "deal_id": deal["deal_id"],
            "enquiry_id": deal["enquiry_id"],
            "property_id": deal["property_id"],
            "final_price": final_price_val,
            "payment_mode": deal.get("payment_mode", "token"),
            "token_amount": deal.get("token_amount"),
            "balance_left": deal.get("balance_left"),
            "moving_charges": deal.get("moving_charges"),
            "doc_charges": deal.get("doc_charges"),
            "final_commission": deal.get("final_commission"),
            "message": f"Deal {deal['deal_id']} closed at Final Price ₹{float(final_price_val or 0):,.0f}",
        },
    )
    await log_activity(
        db=db,
        event_type="deal.closed",
        entity_type="enquiry",
        entity_id=deal["enquiry_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={
            "deal_id": deal["deal_id"],
            "property_id": deal["property_id"],
            "final_price": final_price_val,
            "message": f"Deal {deal['deal_id']} finalized at ₹{float(final_price_val or 0):,.0f} and moved to Closed Deals",
        },
    )
    if deal.get("property_id") and deal["property_id"] != "OTHER":
        await log_activity(
            db=db,
            event_type="deal.closed",
            entity_type="property",
            entity_id=deal["property_id"],
            actor_id=actor_id,
            actor_name=actor_name,
            actor_role=actor_role,
            details={
                "deal_id": deal["deal_id"],
                "enquiry_id": deal["enquiry_id"],
                "final_price": final_price_val,
                "message": f"Deal {deal['deal_id']} finalized at ₹{float(final_price_val or 0):,.0f} (documentation complete)",
            },
        )

    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title="Deal Finalized!",
        body=f"Deal {deal['deal_id']} ({deal.get('customer_name')}) completed documentation and moved to Closed Deals.",
        notification_type="deal_closed",
        entity_type="deal",
        entity_id=deal["deal_id"],
    )

    # Notify Field Executive(s) who handled visits for this enquiry/property
    visit_query = {"enquiry_id": deal["enquiry_id"]}
    if deal.get("property_id") and deal["property_id"] != "OTHER":
        visit_query["property_id"] = deal["property_id"]
    related_visits = await db.visits.find(visit_query).to_list(length=50)
    notified_field_ids = set()
    for v in related_visits:
        for fid in [v.get("assigned_to"), v.get("completed_by"), v.get("claimed_by")]:
            if fid and str(fid) != actor_id and str(fid) not in notified_field_ids:
                notified_field_ids.add(str(fid))
                await create_in_app_notification(
                    db=db,
                    user_id=str(fid),
                    title=f"Deal Closed on Your Visit ({deal['deal_id']})",
                    body=f"Deal for {deal.get('customer_name') or deal['enquiry_id']} on {deal.get('property_society') or deal['property_id']} has been closed!",
                    notification_type="deal_closed",
                    entity_type="deal",
                    entity_id=deal["deal_id"],
                )
    return serialize_deal(updated)


@router.post("/{deal_id}/void-tenure", response_model=DealResponse)
async def void_deal_tenure(
    deal_id: str,
    payload: DealVoidTenureRequest,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if current_user.get("role") == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")
    if deal.get("deal_stage") in ("aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"This deal is already {deal.get('deal_stage')}.")

    now = datetime.now(timezone.utc)
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    await db.deals.update_one(
        {"deal_id": deal["deal_id"]},
        {
            "$set": {
                "deal_stage": "voided",
                "customer_id": None,
                "void_reason": payload.reason.strip(),
                "void_type": payload.void_type,
                "voided_at": now,
                "updated_at": now,
            }
        },
    )
    if deal.get("enquiry_id"):
        await db.enquiries.update_one(
            {"enquiry_id": deal["enquiry_id"]},
            {"$set": {"customer_id": None, "updated_at": now}},
        )
    if deal.get("customer_id"):
        await log_activity(
            db=db,
            event_type="customer_id.removed",
            entity_type="deal",
            entity_id=deal["deal_id"],
            actor_id=actor_id,
            actor_name=actor_name,
            actor_role=actor_role,
            details={"removed_customer_id": deal.get("customer_id"), "reason": "Deal Voided", "message": f"Customer ID {deal.get('customer_id')} removed after deal void"},
        )

    # Re-open property back to available
    if deal.get("property_id") and deal["property_id"] != "OTHER":
        await db.properties.update_one(
            {"property_id": deal["property_id"]},
            {
                "$set": {
                    "status": "available",
                    "is_external": False,
                    "closed_deal_at": None,
                    "closed_enquiry_id": None,
                    "updated_at": now,
                    "updated_by": actor_id,
                }
            },
        )
        await log_activity(
            db=db,
            event_type="deal.tenure_voided",
            entity_type="property",
            entity_id=deal["property_id"],
            actor_id=actor_id,
            actor_name=actor_name,
            actor_role=actor_role,
            details={"deal_id": deal["deal_id"], "void_type": payload.void_type, "reason": payload.reason.strip(), "message": f"Tenure voided ({payload.void_type}); property re-opened as available"},
        )

    # PRD Rule: Voiding a closed deal reopens ONLY the Inventory, NOT the Customer Enquiry
    relogged_enquiry_id = None

    await log_activity(
        db=db,
        event_type="deal.tenure_voided",
        entity_type="deal",
        entity_id=deal["deal_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"deal_id": deal["deal_id"], "void_type": payload.void_type, "reason": payload.reason.strip(), "relogged_enquiry_id": relogged_enquiry_id},
    )

    updated = await db.deals.find_one({"deal_id": deal["deal_id"]})
    return serialize_deal(updated)


@router.post("/{deal_id}/abort-request", response_model=DealResponse)
async def request_deal_abort(
    deal_id: str,
    payload: DealAbortRequest,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    """Addendum Rule 5: Executive submits an Abort Request routed to Admin for approval."""
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if current_user.get("role") == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")
    if deal.get("deal_stage") in ("aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"This deal is already {deal.get('deal_stage')}.")
    if deal.get("deal_stage") in ("closed", "aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"Cannot request abort on a deal in stage '{deal.get('deal_stage')}'.")
    if deal.get("abort_request_status") == "pending":
        raise HTTPException(status_code=409, detail="An abort request is already pending for this deal.")

    now = datetime.now(timezone.utc)
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"

    await db.deals.update_one(
        {"deal_id": deal["deal_id"]},
        {
            "$set": {
                "abort_request_status": "pending",
                "abort_request_reason": payload.reason.strip(),
                "abort_requested_by_id": actor_id,
                "abort_requested_by_name": actor_name,
                "abort_requested_at": now,
                "updated_at": now,
            }
        },
    )
    await broadcast_notification(
        db=db,
        target_roles=["super_admin", "admin"],
        title=f"Abort Request: Deal {deal['deal_id']}",
        body=f"{actor_name} requested to abort Closing Deal {deal['deal_id']}. Reason: {payload.reason.strip()}",
        notification_type="deal_abort_request",
        entity_type="deal",
        entity_id=deal["deal_id"],
    )
    updated = await db.deals.find_one({"deal_id": deal["deal_id"]})
    return serialize_deal(updated)


@router.post("/{deal_id}/abort-approve", response_model=DealResponse)
async def decide_deal_abort(
    deal_id: str,
    payload: DealAbortDecision,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin"])),
):
    """Addendum Rule 5: Only Admin/Super Admin can approve or reject an Abort Request."""
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if current_user.get("role") == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")
    if deal.get("deal_stage") in ("aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"This deal is already {deal.get('deal_stage')}.")

    now = datetime.now(timezone.utc)
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "Admin"

    if payload.approve:
        await db.deals.update_one(
            {"deal_id": deal["deal_id"]},
            {
                "$set": {
                    "deal_stage": "aborted",
                    "customer_id": None,
                    "abort_request_status": "approved",
                    "abort_decided_by": actor_name,
                    "abort_decided_at": now,
                    "final_remarks": payload.admin_notes or deal.get("abort_request_reason"),
                    "updated_at": now,
                }
            },
        )
        if deal.get("enquiry_id"):
            await db.enquiries.update_one(
                {"enquiry_id": deal["enquiry_id"]},
                {
                    "$set": {
                        "status": "aborted",
                        "abort_reason": payload.admin_notes or deal.get("abort_request_reason") or "Deal aborted",
                        "customer_id": None,
                        "has_active_meeting": False,
                        "active_meeting_count": 0,
                        "updated_at": now,
                    }
                },
            )
        if deal.get("customer_id"):
            await log_activity(
                db=db,
                event_type="customer_id.removed",
                entity_type="deal",
                entity_id=deal["deal_id"],
                actor_id=actor_id,
                actor_name=actor_name,
                actor_role=current_user.get("role", "admin"),
                details={"removed_customer_id": deal.get("customer_id"), "reason": "Deal Aborted", "message": f"Customer ID {deal.get('customer_id')} removed after deal abort"},
            )
        if deal.get("property_id") and deal["property_id"] != "OTHER":
            await db.properties.update_one(
                {"property_id": deal["property_id"]},
                {"$set": {"status": "available", "updated_at": now, "updated_by": actor_id}},
            )
    else:
        await db.deals.update_one(
            {"deal_id": deal["deal_id"]},
            {
                "$set": {
                    "abort_request_status": "rejected",
                    "abort_decided_by": actor_name,
                    "abort_decided_at": now,
                    "updated_at": now,
                }
            },
        )
    updated = await db.deals.find_one({"deal_id": deal["deal_id"]})
    return serialize_deal(updated)


@router.delete("/{deal_id}", status_code=status.HTTP_200_OK)
async def delete_deal(
    deal_id: str,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if current_user.get("role") == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")
    if deal.get("deal_stage") in ("aborted", "voided"):
        raise HTTPException(status_code=400, detail=f"This deal is already {deal.get('deal_stage')}.")

    await db.deals.delete_one({"deal_id": deal["deal_id"]})
    now = datetime.now(timezone.utc)
    if deal.get("property_id") and deal["property_id"] != "OTHER" and deal.get("deal_stage") == "closing":
        other_active = await db.deals.find_one({
            "property_id": deal["property_id"],
            "deal_stage": {"$in": ["closing", "closed"]},
        })
        if not other_active:
            await db.properties.update_one(
                {"property_id": deal["property_id"]},
                {"$set": {"status": "available", "closed_enquiry_id": None, "updated_at": now}},
            )
    if deal.get("enquiry_id") and deal.get("deal_stage") == "closing":
        await db.enquiries.update_one(
            {"enquiry_id": deal["enquiry_id"], "status": {"$in": ["closing", "closing_initiated"]}},
            {"$set": {"status": "in_progress", "updated_at": now}},
        )
    actor_name = current_user.get("full_name") or current_user.get("email") or "Admin"
    await log_activity(
        db=db,
        event_type="deal.deleted",
        entity_type="deal",
        entity_id=deal["deal_id"],
        actor_id=str(current_user["_id"]),
        actor_name=actor_name,
        actor_role=current_user.get("role", "admin"),
        details={"deal_id": deal["deal_id"], "enquiry_id": deal.get("enquiry_id"), "property_id": deal.get("property_id")},
    )
    return {"message": f"Deal {deal['deal_id']} deleted", "id": deal["deal_id"]}


from pydantic import BaseModel as _DealPydanticBase


class DealAdminUpdateRequest(_DealPydanticBase):
    deal_stage: Optional[str] = None
    deal_amount: Optional[float] = None
    owner_ask: Optional[float] = None
    customer_says: Optional[float] = None
    final_price: Optional[float] = None
    broker_other_details: Optional[str] = None
    notes: Optional[str] = None
    token_amount: Optional[float] = None
    token_status: Optional[str] = None
    token_notes: Optional[str] = None


class AbortRequestUpdatePayload(_DealPydanticBase):
    reason: Optional[str] = None
    status: Optional[str] = None
    admin_notes: Optional[str] = None


@router.patch("/{deal_id}", response_model=DealResponse, summary="Edit deal details/stage (Admin / Super Admin)")
async def update_deal_admin(
    deal_id: str,
    payload: DealAdminUpdateRequest,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    canonical_id = deal_id.strip().upper()
    deal = await db.deals.find_one({"deal_id": canonical_id})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")

    updates = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if not updates:
        return serialize_deal(deal)

    now = datetime.now(timezone.utc)
    updates["updated_at"] = now
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "Admin"

    await db.deals.update_one({"_id": deal["_id"]}, {"$set": updates})
    if "deal_stage" in updates and deal.get("property_id") and deal["property_id"] != "OTHER":
        new_stage = str(updates["deal_stage"]).lower()
        prop_id_val = deal["property_id"]
        if new_stage == "closing":
            await db.properties.update_one(
                {"property_id": prop_id_val},
                {"$set": {"status": "reserved", "closed_enquiry_id": deal.get("enquiry_id"), "updated_at": now, "updated_by": actor_id}},
            )
        elif new_stage == "closed":
            target_st = "rented" if str(deal.get("transaction_type") or "rent").lower() == "rent" else "sold"
            await db.properties.update_one(
                {"property_id": prop_id_val},
                {"$set": {"status": target_st, "is_external": False, "closed_deal_at": now, "closed_enquiry_id": deal.get("enquiry_id"), "updated_at": now, "updated_by": actor_id}},
            )
        elif new_stage in ("aborted", "voided"):
            other_active = await db.deals.find_one({
                "property_id": prop_id_val,
                "deal_id": {"$ne": deal["deal_id"]},
                "deal_stage": {"$in": ["closing", "closed"]},
            })
            if not other_active:
                await db.properties.update_one(
                    {"property_id": prop_id_val},
                    {"$set": {"status": "available", "closed_deal_at": None, "closed_enquiry_id": None, "updated_at": now, "updated_by": actor_id}},
                )
    await log_activity(
        db=db,
        entity_type="deal",
        entity_id=canonical_id,
        event_type="deal.updated",
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=current_user.get("role", "admin"),
        details={"updated_fields": list(updates.keys()), "message": f"Updated deal details ({', '.join(updates.keys())})"},
    )
    updated = await db.deals.find_one({"_id": deal["_id"]})
    return serialize_deal(updated)


@router.patch("/{deal_id}/abort-request", response_model=DealResponse, summary="Edit abort request (Super Admin / Admin)")
async def update_abort_request(
    deal_id: str,
    payload: AbortRequestUpdatePayload,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    canonical_id = deal_id.strip().upper()
    deal = await db.deals.find_one({"deal_id": canonical_id})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    abort_req = dict(deal.get("abort_request") or {})
    if payload.reason is not None:
        abort_req["reason"] = payload.reason.strip()
    if payload.status is not None:
        abort_req["status"] = payload.status.strip()
    if payload.admin_notes is not None:
        abort_req["admin_notes"] = payload.admin_notes.strip()
    abort_req["updated_at"] = datetime.now(timezone.utc)

    await db.deals.update_one(
        {"_id": deal["_id"]},
        {"$set": {"abort_request": abort_req, "updated_at": datetime.now(timezone.utc)}},
    )
    await log_activity(
        db=db,
        entity_type="deal",
        entity_id=canonical_id,
        event_type="deal.abort_request_updated",
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name") or current_user.get("email") or "Admin",
        actor_role=current_user.get("role", "admin"),
        details={"message": f"Updated abort request for {canonical_id}"},
    )
    updated = await db.deals.find_one({"_id": deal["_id"]})
    return serialize_deal(updated)


@router.delete("/{deal_id}/abort-request", response_model=DealResponse, summary="Delete abort request (Super Admin / Admin)")
async def delete_abort_request(
    deal_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    canonical_id = deal_id.strip().upper()
    deal = await db.deals.find_one({"deal_id": canonical_id})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    await db.deals.update_one(
        {"_id": deal["_id"]},
        {"$set": {"abort_request": None, "updated_at": datetime.now(timezone.utc)}},
    )
    await log_activity(
        db=db,
        entity_type="deal",
        entity_id=canonical_id,
        event_type="deal.abort_request_deleted",
        actor_id=str(current_user["_id"]),
        actor_name=current_user.get("full_name") or current_user.get("email") or "Admin",
        actor_role=current_user.get("role", "admin"),
        details={"message": f"Deleted abort request for {canonical_id}"},
    )
    updated = await db.deals.find_one({"_id": deal["_id"]})
    return serialize_deal(updated)


@router.get("/{deal_id}/timeline", summary="Individual deal timeline with actor names and notes")
async def get_deal_timeline(
    deal_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    role = current_user.get("role", "executive")
    if role == "field_executive":
        raise HTTPException(status_code=403, detail="Field Executives cannot access deal history.")
    db = get_database()
    canonical_id = deal_id.strip().upper()
    deal = await db.deals.find_one({"deal_id": canonical_id})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if role == "executive" and deal.get("responsible_executive_id") != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Executive or Admin can update this deal.")

    enq_id = deal.get("enquiry_id")
    prop_id = deal.get("property_id")
    or_clauses: List[Dict[str, Any]] = [
        {"entity_type": "deal", "entity_id": canonical_id},
        {"details.deal_id": canonical_id},
    ]
    if enq_id:
        or_clauses.append({"entity_type": "enquiry", "entity_id": enq_id})
        or_clauses.append({"details.enquiry_id": enq_id})
    if prop_id and prop_id != "OTHER":
        or_clauses.append({"entity_type": "property", "entity_id": prop_id})

    logs = await db.activity_events.find({
        "$and": [
            {"$or": or_clauses},
            {"event_type": {"$nin": ["enquiry.viewed", "property.viewed"]}},
        ]
    }).sort("created_at", -1).to_list(length=400)
    seen_keys = set()
    timeline_items = []
    _PLAIN_EVENT_MAP = {
        "property.created": "Property added",
        "property.updated": "Property details updated",
        "property.verified": "Property verified",
        "property.verification_updated": "Verification checklist updated",
        "property.verification_reverted": "Verification reverted by Admin",
        "policy.updated": "15-Day Policy updated",
        "enquiry.created": "Enquiry created",
        "enquiry.updated": "Enquiry updated",
        "enquiry.claimed": "Enquiry accepted",
        "enquiry.status_changed": "Enquiry status updated",
        "visit.created": "Visit scheduled",
        "visit.claimed": "Visit accepted",
        "visit.rescheduled": "Visit rescheduled",
        "visit.completed": "Visit completed",
        "visit.cancelled": "Visit cancelled",
        "meeting.created": "Meeting scheduled",
        "meeting.rescheduled": "Meeting rescheduled",
        "meeting.completed": "Meeting completed",
        "meeting.deal_closed": "Meeting marked successful",
        "meeting.followup": "Meeting follow-up logged",
        "meeting.failed": "Meeting marked unsuccessful",
        "deal.closing_initiated": "Moved to Closing Deals",
        "deal.closed": "Deal closed",
        "deal.aborted": "Deal aborted",
        "deal.voided": "Tenure voided",
    }
    for l in logs:
        det = l.get("details") or {}
        ev_type = str(l.get("event_type") or "")
        raw_msg = det.get("message") or det.get("reason") or det.get("notes") or det.get("remarks") or ""
        if raw_msg:
            msg = (
                str(raw_msg)
                .replace("photos_collected=Yes", "Photos collected")
                .replace("photos_collected=No", "Photos unchecked")
                .replace("video_collected=Yes", "Property video collected")
                .replace("video_collected=No", "Property video unchecked")
                .replace("posted_listed=Yes", "Posted / Listed")
                .replace("posted_listed=No", "Listing unchecked")
            )
        else:
            msg = _PLAIN_EVENT_MAP.get(ev_type.lower(), ev_type.replace(".", " — ").replace("_", " ").title())
        ts = ensure_utc(l.get("created_at"))
        dedup_key = (ev_type, ts.isoformat() if ts else "", msg)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        timeline_items.append({
            "event_type": ev_type,
            "actor_name": l.get("actor_name") or "Staff",
            "actor_role": l.get("actor_role") or "",
            "message": msg,
            "details": det,
            "created_at": ts,
        })

    return {
        "deal_id": canonical_id,
        "items": timeline_items,
    }
