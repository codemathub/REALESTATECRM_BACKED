import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.app.core.database import get_database
from backend.app.core.datetime_utils import ensure_utc
from backend.app.core.deps import get_current_user, require_roles
from backend.app.schemas.deal import (
    DealChecklistUpdateRequest,
    DealListResponse,
    DealResponse,
    DealVoidTenureRequest,
)
from backend.app.services.notification_service import broadcast_notification
from backend.app.services.property_service import log_activity
from backend.app.services.sequence_service import generate_enquiry_id

router = APIRouter()


def serialize_deal(doc: Dict[str, Any]) -> DealResponse:
    return DealResponse(
        id=str(doc["_id"]),
        deal_id=doc["deal_id"],
        enquiry_id=doc["enquiry_id"],
        customer_id=doc["customer_id"],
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
            "pan_or_id": False,
            "rent_agreement_signed": False,
            "police_verification": False,
            "society_noc_move_in": False,
        },
        first_party_name=doc.get("first_party_name"),
        first_party_phone=doc.get("first_party_phone"),
        second_party_name=doc.get("second_party_name"),
        second_party_phone=doc.get("second_party_phone"),
        tenure_months=doc.get("tenure_months"),
        lock_in_months=doc.get("lock_in_months"),
        agreement_start_date=ensure_utc(doc["agreement_start_date"]) if doc.get("agreement_start_date") else None,
        void_reason=doc.get("void_reason"),
        void_type=doc.get("void_type"),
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

    now = datetime.now(timezone.utc)
    update_fields: Dict[str, Any] = {"updated_at": now}

    if payload.token_checklist is not None:
        update_fields["token_checklist"] = payload.token_checklist.model_dump()
    if payload.doc_checklist is not None:
        update_fields["doc_checklist"] = payload.doc_checklist.model_dump()

    for field in [
        "token_amount",
        "final_payment_amount",
        "first_party_name",
        "first_party_phone",
        "second_party_name",
        "second_party_phone",
        "tenure_months",
        "lock_in_months",
        "final_remarks",
    ]:
        val = getattr(payload, field)
        if val is not None:
            update_fields[field] = val

    for dt_field in ["token_date", "final_payment_date", "agreement_start_date"]:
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

    if deal.get("deal_stage") == "closed":
        return serialize_deal(deal)

    now = datetime.now(timezone.utc)
    await db.deals.update_one(
        {"deal_id": deal["deal_id"]},
        {"$set": {"deal_stage": "closed", "finalized_at": now, "updated_at": now}},
    )
    await db.enquiries.update_one(
        {"enquiry_id": deal["enquiry_id"]},
        {"$set": {"status": "deal_closed", "closed_at": now, "updated_at": now}},
    )

    updated = await db.deals.find_one({"deal_id": deal["deal_id"]})
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    await log_activity(
        db=db,
        event_type="deal.closed",
        entity_type="deal",
        entity_id=deal["deal_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"deal_id": deal["deal_id"], "enquiry_id": deal["enquiry_id"], "property_id": deal["property_id"]},
    )
    await log_activity(
        db=db,
        event_type="deal.closed",
        entity_type="enquiry",
        entity_id=deal["enquiry_id"],
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        details={"deal_id": deal["deal_id"], "property_id": deal["property_id"], "message": f"Deal {deal['deal_id']} finalized and moved to Closed Deals"},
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
            details={"deal_id": deal["deal_id"], "enquiry_id": deal["enquiry_id"], "message": f"Deal {deal['deal_id']} finalized (documentation complete)"},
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
    return serialize_deal(updated)


@router.post("/{deal_id}/void-tenure", response_model=DealResponse)
async def void_deal_tenure(
    deal_id: str,
    payload: DealVoidTenureRequest,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin", "executive"])),
):
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")

    now = datetime.now(timezone.utc)
    actor_id = str(current_user["_id"])
    actor_name = current_user.get("full_name") or current_user.get("email") or "User"
    actor_role = current_user.get("role", "executive")

    await db.deals.update_one(
        {"deal_id": deal["deal_id"]},
        {
            "$set": {
                "deal_stage": "voided",
                "void_reason": payload.reason.strip(),
                "void_type": payload.void_type,
                "voided_at": now,
                "updated_at": now,
            }
        },
    )

    # Re-open property back to available
    if deal.get("property_id") and deal["property_id"] != "OTHER":
        await db.properties.update_one(
            {"property_id": deal["property_id"]},
            {
                "$set": {
                    "status": "available",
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

    relogged_enquiry_id = None
    if payload.relog_enquiry:
        orig_enq = await db.enquiries.find_one({"enquiry_id": deal["enquiry_id"]})
        if orig_enq:
            new_enq_id = await generate_enquiry_id(db)
            new_enq = {
                "enquiry_id": new_enq_id,
                "customer_id": orig_enq["customer_id"],
                "customer_name": orig_enq.get("customer_name"),
                "customer_phone": orig_enq.get("customer_phone"),
                "transaction_type": orig_enq.get("transaction_type", "rent"),
                "bhk": orig_enq.get("bhk"),
                "furnishing": orig_enq.get("furnishing"),
                "budget_min": orig_enq.get("budget_min", 0),
                "budget_max": orig_enq.get("budget_max", 0),
                "preferred_locations": orig_enq.get("preferred_locations", []),
                "preferred_societies": orig_enq.get("preferred_societies", []),
                "tenant_preference": orig_enq.get("tenant_preference"),
                "lead_source": orig_enq.get("lead_source"),
                "move_in_date": orig_enq.get("move_in_date"),
                "remarks": f"Re-logged after tenure void of {deal['deal_id']}: {payload.reason.strip()}",
                "status": "new",
                "claimed_by": None,
                "claimed_by_name": None,
                "is_locked": False,
                "created_by": actor_id,
                "created_at": now,
                "updated_at": now,
            }
            await db.enquiries.insert_one(new_enq)
            relogged_enquiry_id = new_enq_id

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


@router.delete("/{deal_id}", status_code=status.HTTP_200_OK)
async def delete_deal(
    deal_id: str,
    current_user: Dict[str, Any] = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    deal = await db.deals.find_one({"deal_id": deal_id.upper()})
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")

    await db.deals.delete_one({"deal_id": deal["deal_id"]})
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
