import re
from typing import List, Optional, Any
from datetime import datetime, timezone, timedelta
from bson import ObjectId
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from backend.app.core.database import get_database
from backend.app.core.deps import require_roles

router = APIRouter(prefix="/audit", tags=["Audit Log"])

ACTION_LABELS = {
    "user.deleted": "User Deleted",
    "user.reactivated": "User Reactivated",
    "user.deactivated": "User Deactivated",
    "user.created": "User Account Created",
    "user.updated": "User Updated",
    "auth.login_success": "User Logged In",
    "auth.login_override": "Emergency Super Admin Override",
    "auth.password_reset": "Password Reset Issued",
    "auth.token_revoke": "Global Sessions Purged",
    "auth.failed": "Failed Login Attempt",
    "property.created": "Property Listed",
    "property.updated": "Property Details Updated",
    "property.verified": "Property Verified",
    "property.verification_updated": "Verification Checklist Updated",
    "property.verification_reverted": "Verification Reverted by Admin",
    "property.archived": "Property Archived",
    "property.unarchived": "Property Restored",
    "property.deleted": "Property Permanently Deleted",
    "policy.updated": "15-Day Policy Updated",
    "policy.task_assigned": "15-Day Policy Task Assigned",
    "policy.task_completed": "15-Day Policy Task Completed",
    "customer.created": "Client Profile Registered",
    "customer.updated": "Client Details Updated",
    "customer.deleted": "Customer Permanently Deleted",
    "enquiry.created": "New Enquiry Logged",
    "enquiry.claimed": "Enquiry Claimed",
    "enquiry.reassigned": "Enquiry Reassigned",
    "enquiry.status_updated": "Enquiry Status Changed",
    "enquiry.followup_added": "Follow-Up Note Added",
    "enquiry.aborted": "Enquiry Closed / Aborted",
    "enquiry.deleted": "Enquiry Permanently Deleted",
    "followup.scheduled": "Follow-Up Scheduled",
    "followup.completed": "Follow-Up Completed",
    "visit.scheduled": "Site Visit Scheduled",
    "visit.confirmed": "Site Visit Confirmed",
    "visit.rescheduled": "Site Visit Rescheduled",
    "visit.completed": "Site Visit Completed",
    "visit.claimed": "Site Visit Claimed",
    "visit.cancelled": "Site Visit Cancelled",
    "visit.deleted": "Site Visit Permanently Deleted",
    "meeting.scheduled": "Meeting Scheduled",
    "meeting.rescheduled": "Meeting Rescheduled",
    "meeting.followup": "Meeting Follow-Up Logged",
    "meeting.field_notified": "Field Staff Sent Meeting Notes",
    "meeting.deal_closed": "Meeting Marked Successful",
    "meeting.failed": "Meeting Marked Failed",
    "meeting.deleted": "Meeting Deleted",
    "deal.closing_started": "Deal Moved to Closing",
    "deal.checklist_updated": "Closing Checklist Updated",
    "deal.closed": "Deal Finalized & Closed",
    "deal.abort_requested": "Deal Abort Requested",
    "deal.abort_approved": "Deal Abort Approved",
    "deal.abort_rejected": "Deal Abort Rejected",
    "deal.tenure_voided": "Agreement Marked Void",
    "deal.deleted": "Deal Deleted",
    "task.dispatched": "Task Assigned",
    "task.acknowledged": "Task Accepted",
    "task.completed": "Task Completed",
    "directive.created": "Task Assigned",
    "directive.completed": "Task Completed",
    "directive.cancelled": "Task Cancelled",
}


def build_action_label(event_type: str) -> str:
    if event_type in ACTION_LABELS:
        return ACTION_LABELS[event_type]
    return event_type.replace(".", " ").replace("_", " ").title()


def build_activity_summary(
    event_type: str,
    action_label: str,
    actor_name: str,
    entity_name: str,
    entity_type: str,
    entity_id: str,
    diff: Any,
) -> str:
    target = entity_name or f"{entity_type} #{entity_id}"
    diff_dict = diff if isinstance(diff, dict) else {}

    if event_type == "user.deleted":
        return f"{actor_name} permanently deleted user account ({target})"
    elif event_type == "user.reactivated":
        return f"{actor_name} reactivated user account ({target})"
    elif event_type == "user.deactivated":
        return f"{actor_name} deactivated user account ({target})"
    elif event_type == "user.created":
        role_label = diff_dict.get("role", "staff").replace("_", " ").title()
        return f"{actor_name} created new {role_label} account for {target}"
    elif event_type == "auth.password_reset":
        return f"{actor_name} approved and issued temporary password for {target}"
    elif event_type == "auth.login_override":
        return f"{actor_name} used Super Admin credentials override"
    elif event_type == "auth.login_success":
        return f"{actor_name} logged in successfully"
    elif event_type == "property.created":
        return f"{actor_name} added property {target} to active inventory"
    elif event_type == "property.updated":
        fields = diff_dict.get("updated_fields", [])
        field_str = f" ({', '.join(fields)})" if fields else ""
        return f"{actor_name} updated property {target}{field_str}"
    elif event_type == "property.archived":
        return f"{actor_name} archived property {target}"
    elif event_type == "property.unarchived":
        return f"{actor_name} restored property {target} to active inventory"
    elif event_type in ("property.deleted", "customer.deleted", "enquiry.deleted", "visit.deleted"):
        cascade_parts = []
        enq_cnt = diff_dict.get("deleted_enquiries_count", 0)
        enq_ids = diff_dict.get("deleted_enquiry_ids") or []
        if enq_cnt:
            ids_str = f" [{', '.join(enq_ids[:5])}{'...' if len(enq_ids) > 5 else ''}]" if enq_ids else ""
            cascade_parts.append(f"{enq_cnt} linked enquiry(s){ids_str}")
        v_cnt = diff_dict.get("deleted_visits_count", 0)
        v_ids = diff_dict.get("deleted_visit_ids") or []
        if v_cnt:
            ids_str = f" [{', '.join(v_ids[:5])}{'...' if len(v_ids) > 5 else ''}]" if v_ids else ""
            cascade_parts.append(f"{v_cnt} linked visit(s){ids_str}")
        f_cnt = diff_dict.get("deleted_followups_count", 0)
        if f_cnt:
            cascade_parts.append(f"{f_cnt} linked follow-up(s)")
        cascade_str = f" (Also deleted: {', '.join(cascade_parts)})" if cascade_parts else ""
        kind = event_type.split(".")[0]
        return f"{actor_name} permanently deleted {kind} {target}{cascade_str}"
    elif event_type == "customer.created":
        return f"{actor_name} registered new customer profile {target}"
    elif event_type == "enquiry.created":
        return f"{actor_name} logged client enquiry for {target}"
    elif event_type == "visit.scheduled":
        return f"{actor_name} scheduled site visit for {target}"
    elif event_type == "visit.completed":
        return f"{actor_name} marked site visit for {target} as completed"
    elif event_type == "visit.claimed":
        return f"{actor_name} claimed site visit for {target}"
    elif event_type == "directive.created":
        return f"{actor_name} assigned a task for {target}"
    return f"{actor_name} performed {action_label} on {target}"


class AuditEventResponse(BaseModel):
    id: str
    timestamp: datetime
    actor_id: Optional[str] = None
    actor_name: str
    actor_email: Optional[str] = None
    actor_role: str
    event_type: str
    action_label: Optional[str] = None
    entity_type: str
    entity_id: str
    entity_name: Optional[str] = None
    summary: Optional[str] = None
    diff: Optional[Any] = None
    ip_address: Optional[str] = None
    status: str


class AuditLogListResponse(BaseModel):
    items: List[AuditEventResponse]
    total: int
    page: int = 1
    limit: int = 50
    pages: int = 1


_last_log_purge_at: Optional[datetime] = None


async def purge_expired_logs(db, force: bool = False) -> None:
    """Auto-delete activity_events and audit_logs older than 3 months (90 days)."""
    global _last_log_purge_at
    now = datetime.now(timezone.utc)
    if not force and _last_log_purge_at and (now - _last_log_purge_at) < timedelta(hours=1):
        return
    _last_log_purge_at = now
    cutoff = now - timedelta(days=90)
    try:
        await db.activity_events.delete_many({"created_at": {"$lt": cutoff}})
        await db.audit_logs.delete_many({"created_at": {"$lt": cutoff}})
    except Exception:
        pass


@router.get("", response_model=AuditLogListResponse, summary="Query append-only audit trail (Super Admin / Admin only)")
async def get_audit_logs(
    search: Optional[str] = None,
    event_type: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    actor_id: Optional[str] = None,
    category: Optional[str] = None,
    include_admin: bool = Query(default=False),
    page: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=500),
    skip: int = Query(default=0, ge=0),
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    await purge_expired_logs(db)
    if page is not None:
        skip = (page - 1) * limit
    current_page = (skip // limit) + 1 if limit > 0 else 1
    query: dict = {"event_type": {"$nin": ["enquiry.viewed", "property.viewed"]}}

    cat = (category or "").lower()
    if cat:
        if cat == "enquiry":
            query["entity_type"] = "enquiry"
        elif cat == "properties":
            query["entity_type"] = "property"
        elif cat == "visits":
            query["entity_type"] = "visit"
        elif cat == "meetings":
            query["entity_type"] = "meeting"
        elif cat == "deals":
            query["entity_type"] = "deal"
        elif cat == "performance":
            query["event_type"] = {"$regex": r"^(deal\.|meeting\.|visit\.completed|enquiry\.created)"}
        elif cat == "users":
            query["actor_role"] = {"$in": ["executive", "field_executive"]}
        elif cat == "admin":
            query["actor_role"] = {"$in": ["admin", "super_admin"]}
        elif cat == "policy":
            query["event_type"] = {"$regex": r"^policy\."}
        elif cat == "deletions":
            query["event_type"] = {"$regex": r"\.deleted$"}

    # Hide Admin / Super Admin routine noise by default unless explicitly requested or drilling into a record/user
    if not include_admin and not entity_id and not actor_id and cat not in ("admin", "deletions"):
        if "actor_role" not in query:
            query["actor_role"] = {"$nin": ["admin", "super_admin"]}

    if event_type:
        if event_type == "deletions":
            query["event_type"] = {"$regex": r"\.deleted$"}
        elif event_type.endswith("."):
            query["event_type"] = {"$regex": f"^{re.escape(event_type)}"}
        else:
            query["event_type"] = event_type

    if entity_type:
        query["entity_type"] = entity_type
    if entity_id:
        query["entity_id"] = entity_id
    if actor_id:
        query["actor_id"] = actor_id

    if search and search.strip():
        s = re.escape(search.strip())
        query["$or"] = [
            {"event_type": {"$regex": s, "$options": "i"}},
            {"entity_id": {"$regex": s, "$options": "i"}},
            {"actor_name": {"$regex": s, "$options": "i"}},
            {"actor_role": {"$regex": s, "$options": "i"}},
            {"details.message": {"$regex": s, "$options": "i"}},
            {"details.notes": {"$regex": s, "$options": "i"}},
            {"details.remarks": {"$regex": s, "$options": "i"}},
            {"details.reason": {"$regex": s, "$options": "i"}},
            {"details.customer_name": {"$regex": s, "$options": "i"}},
            {"details.society_name": {"$regex": s, "$options": "i"}},
            {"details.external_property_source": {"$regex": s, "$options": "i"}},
            {"details.external_property_details": {"$regex": s, "$options": "i"}},
        ]

    total = await db.activity_events.count_documents(query)
    cursor = db.activity_events.find(query).sort("created_at", -1).skip(skip).limit(limit)
    raw_events = await cursor.to_list(length=limit)

    # Collect actor and target user ObjectIds for enrichment
    actor_ids = []
    target_user_ids = []
    target_property_ids = []

    for e in raw_events:
        aid = e.get("actor_id")
        if aid and isinstance(aid, ObjectId):
            actor_ids.append(aid)
        elif aid:
            try:
                actor_ids.append(ObjectId(str(aid)))
            except Exception:
                pass

        ent_type = e.get("entity_type")
        ent_id = e.get("entity_id")
        if ent_type == "user" and ent_id:
            if isinstance(ent_id, ObjectId):
                target_user_ids.append(ent_id)
            else:
                try:
                    target_user_ids.append(ObjectId(str(ent_id)))
                except Exception:
                    pass
        elif ent_type == "property" and ent_id:
            target_property_ids.append(str(ent_id).upper())

    user_map = {}
    all_user_ids = list(set(actor_ids + target_user_ids))
    if all_user_ids:
        users = await db.users.find({"_id": {"$in": all_user_ids}}).to_list(length=len(all_user_ids))
        for u in users:
            user_map[str(u["_id"])] = {
                "name": u.get("full_name") or u.get("email", "System User"),
                "email": u.get("email"),
                "role": u.get("role", "executive"),
            }

    prop_map = {}
    if target_property_ids:
        props = await db.properties.find({"property_id": {"$in": target_property_ids}}).to_list(length=len(target_property_ids))
        for p in props:
            prop_map[p["property_id"]] = {
                "society_name": p.get("society_name", ""),
                "property_type": p.get("property_type", ""),
            }

    items = []
    for e in raw_events:
        a_id = str(e["actor_id"]) if e.get("actor_id") else None
        user_info = user_map.get(a_id, {})
        actor_name = e.get("actor_name") or user_info.get("name")
        if not actor_name:
            role = e.get("actor_role", "system")
            if role == "super_admin":
                actor_name = "Super Admin (System)"
            elif role == "system":
                actor_name = "System Automated Engine"
            else:
                actor_name = role.replace("_", " ").title()

        ent_type = e.get("entity_type", "record")
        ent_id = str(e.get("entity_id", "—"))
        diff_payload = e.get("diff") or e.get("details")

        # Resolve Human-Friendly Entity Name
        entity_name = None
        if ent_type == "user":
            u_info = user_map.get(ent_id)
            if u_info:
                u_role = (u_info.get("role") or "").replace("_", " ").title()
                entity_name = f"{u_info['name']} • {u_info['email']}"
            elif isinstance(diff_payload, dict) and diff_payload.get("email"):
                d_role = diff_payload.get("role", "").replace("_", " ").title()
                d_email = diff_payload.get("email")
                d_name = diff_payload.get("name")
                if d_name:
                    entity_name = f"{d_name} • {d_email}"
                else:
                    entity_name = f"{d_email} ({d_role})" if d_role else d_email
            else:
                entity_name = f"User Account #{ent_id[:8]}..."
        elif ent_type == "property":
            pid = ent_id.upper()
            p_info = prop_map.get(pid)
            if p_info and p_info.get("society_name"):
                entity_name = f"{pid} ({p_info['society_name']})"
            elif isinstance(diff_payload, dict) and diff_payload.get("society_name"):
                ptype = f" • {diff_payload['property_type']}" if diff_payload.get("property_type") else ""
                entity_name = f"{pid} ({diff_payload['society_name']}{ptype})"
            else:
                entity_name = f"Property #{pid}"
        elif ent_type == "customer":
            if isinstance(diff_payload, dict) and diff_payload.get("customer_name"):
                phone = f" • {diff_payload['primary_phone']}" if diff_payload.get("primary_phone") else ""
                entity_name = f"{diff_payload['customer_name']}{phone}"
            elif isinstance(diff_payload, dict) and diff_payload.get("name"):
                entity_name = diff_payload["name"]
            else:
                entity_name = f"Customer #{ent_id}"
        elif ent_type == "enquiry":
            if isinstance(diff_payload, dict) and diff_payload.get("customer_name"):
                lf = f" ({diff_payload['looking_for']})" if diff_payload.get("looking_for") else ""
                entity_name = f"#{ent_id} • {diff_payload['customer_name']}{lf}"
            else:
                entity_name = f"Enquiry #{ent_id}"
        elif ent_type == "visit":
            if isinstance(diff_payload, dict) and (diff_payload.get("customer_name") or diff_payload.get("property_id")):
                parts = [p for p in [diff_payload.get("customer_name"), diff_payload.get("property_id")] if p]
                entity_name = f"#{ent_id} • {' / '.join(parts)}"
            else:
                entity_name = f"Site Visit #{ent_id}"
        else:
            entity_name = f"{ent_type.title()} #{ent_id}"

        ev_type = e.get("event_type", "action")
        action_label = build_action_label(ev_type)
        summary = build_activity_summary(
            event_type=ev_type,
            action_label=action_label,
            actor_name=actor_name,
            entity_name=entity_name,
            entity_type=ent_type,
            entity_id=ent_id,
            diff=diff_payload,
        )

        items.append(
            AuditEventResponse(
                id=str(e["_id"]),
                timestamp=e.get("created_at") or datetime.now(timezone.utc),
                actor_id=a_id,
                actor_name=actor_name,
                actor_email=user_info.get("email"),
                actor_role=e.get("actor_role", "system"),
                event_type=ev_type,
                action_label=action_label,
                entity_type=ent_type,
                entity_id=ent_id,
                entity_name=entity_name,
                summary=summary,
                diff=diff_payload,
                ip_address=e.get("ip_address") or "127.0.0.1",
                status=e.get("status", "success"),
            )
        )

    total_pages = max(1, (total + limit - 1) // limit) if limit > 0 else 1
    return AuditLogListResponse(items=items, total=total, page=current_page, limit=limit, pages=total_pages)


@router.get("/employee-performance/{user_id}", summary="Detailed per-employee performance breakdown (Admin / Super Admin)")
async def get_employee_performance_detail(
    user_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    if not ObjectId.is_valid(user_id):
        return {"user": None, "visits": {}, "enquiries": {}, "meetings": {}, "deals": {}, "other_actions": {}}
    user_doc = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user_doc:
        return {"user": None, "visits": {}, "enquiries": {}, "meetings": {}, "deals": {}, "other_actions": {}}

    uid = str(user_doc["_id"])
    visits = await db.visits.find({"$or": [{"assigned_to": uid}, {"scheduled_by": uid}, {"claimed_by": uid}]}).sort("created_at", -1).limit(100).to_list(100)
    enquiries = await db.enquiries.find({"$or": [{"claimed_by": uid}, {"assigned_to": uid}, {"created_by": uid}]}).sort("created_at", -1).limit(100).to_list(100)
    meetings = await db.meetings.find({"$or": [{"scheduled_by_id": uid}, {"responsible_user_id": uid}, {"completed_by_id": uid}]}).sort("created_at", -1).limit(100).to_list(100)
    deals = await db.deals.find({"$or": [{"responsible_executive_id": uid}, {"created_by": uid}, {"closed_by": uid}]}).sort("created_at", -1).limit(100).to_list(100)
    other_events = await db.activity_events.find({
        "actor_id": uid,
        "event_type": {"$regex": r"^(property\.verif|policy\.|task\.|followup\.)"},
    }).sort("created_at", -1).limit(100).to_list(100)

    def _clean(doc, etype, eid_key):
        return {
            "id": str(doc.get(eid_key) or doc.get("_id")),
            "entity_type": etype,
            "entity_id": str(doc.get(eid_key) or doc.get("_id")),
            "title": doc.get("customer_name") or doc.get("society_name") or doc.get("title") or str(doc.get(eid_key) or ""),
            "subtitle": doc.get("property_society") or doc.get("property_label") or doc.get("location") or doc.get("looking_for") or "",
            "status": doc.get("status") or doc.get("deal_stage") or "",
            "notes": doc.get("remarks") or doc.get("notes") or doc.get("field_notes") or doc.get("reschedule_reason") or doc.get("outcome") or "",
            "timestamp": (doc.get("updated_at") or doc.get("created_at") or datetime.now(timezone.utc)).isoformat(),
        }

    return {
        "user": {
            "id": uid,
            "full_name": user_doc.get("full_name") or user_doc.get("email"),
            "email": user_doc.get("email"),
            "role": user_doc.get("role", "executive"),
        },
        "visits": {
            "total": len(visits),
            "scheduled": sum(1 for v in visits if v.get("status") in ("scheduled", "confirmed", "claimed")),
            "completed": sum(1 for v in visits if v.get("status") == "completed"),
            "rescheduled": sum(1 for v in visits if v.get("status") == "rescheduled" or (v.get("rescheduled_count") or 0) > 0),
            "items": [_clean(v, "visit", "visit_id") for v in visits],
        },
        "enquiries": {
            "total": len(enquiries),
            "claimed": sum(1 for e in enquiries if str(e.get("claimed_by") or "") == uid),
            "assigned": sum(1 for e in enquiries if str(e.get("assigned_to") or "") == uid),
            "items": [_clean(e, "enquiry", "enquiry_id") for e in enquiries],
        },
        "meetings": {
            "total": len(meetings),
            "scheduled": sum(1 for m in meetings if m.get("status") in ("scheduled", "rescheduled")),
            "followup": sum(1 for m in meetings if m.get("status") == "meeting_followup"),
            "deal_closed": sum(1 for m in meetings if m.get("status") == "deal_closed"),
            "failed": sum(1 for m in meetings if m.get("status") == "meeting_fail"),
            "items": [_clean(m, "meeting", "id") for m in meetings],
        },
        "deals": {
            "total": len(deals),
            "closing": sum(1 for d in deals if d.get("deal_stage") == "closing"),
            "closed": sum(1 for d in deals if d.get("deal_stage") == "closed"),
            "items": [_clean(d, "deal", "deal_id") for d in deals],
        },
        "other_actions": {
            "total": len(other_events),
            "items": [
                {
                    "id": str(ev["_id"]),
                    "entity_type": ev.get("entity_type", "property"),
                    "entity_id": str(ev.get("entity_id") or ""),
                    "title": build_action_label(ev.get("event_type", "")),
                    "subtitle": str(ev.get("entity_id") or ""),
                    "status": "done",
                    "notes": (ev.get("details") or {}).get("message") or "",
                    "timestamp": (ev.get("created_at") or datetime.now(timezone.utc)).isoformat(),
                }
                for ev in other_events
            ],
        },
    }


@router.get("/15-day-policy", summary="List all 15-Day Policy properties (Admin / Super Admin)")
async def list_15_day_policy_properties(
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    now = datetime.now(timezone.utc)
    props = await db.properties.find({
        "$or": [{"policy_plan": "15_days"}, {"priority_status": "top_priority"}]
    }).sort("created_at", -1).limit(200).to_list(200)

    items = []
    for p in props:
        start_dt = p.get("policy_start_date") or p.get("created_at")
        days_elapsed = 0
        days_remaining = 15
        if start_dt:
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
            days_elapsed = max(0, (now - start_dt).days)
            days_remaining = max(0, 15 - days_elapsed)
        items.append({
            "property_id": p.get("property_id"),
            "society_name": p.get("society_name"),
            "unit_no": p.get("unit_no"),
            "location": p.get("location"),
            "owner_name": p.get("owner_name"),
            "property_type": p.get("property_type"),
            "transaction_type": p.get("transaction_type"),
            "expected_amount": p.get("expected_amount"),
            "policy_plan": p.get("policy_plan", "15_days"),
            "policy_agreement_signed": bool(p.get("policy_agreement_signed", False)),
            "policy_start_date": start_dt.isoformat() if start_dt else None,
            "days_elapsed": days_elapsed,
            "days_remaining": days_remaining,
            "is_verified": bool(p.get("is_verified", False)),
            "verified_by_name": p.get("verified_by_name"),
            "policy_task_status": p.get("policy_task_status"),
            "policy_task_assigned_to": p.get("policy_task_assigned_to"),
            "policy_task_completed_by": p.get("policy_task_completed_by"),
            "verification_checklist": p.get("verification_checklist") or {},
            "verification_links": p.get("verification_links") or {},
            "created_by_name": p.get("created_by_name"),
            "created_at": p.get("created_at").isoformat() if p.get("created_at") else None,
        })
    return {"items": items, "total": len(items)}


@router.get("/15-day-policy/{property_id}/lifecycle", summary="Full Start-to-End 15-Day Policy lifecycle for a property")
async def get_15_day_policy_lifecycle(
    property_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    pid = property_id.strip().upper()
    prop = await db.properties.find_one({"property_id": pid})
    if not prop:
        return {"property": None, "milestones": [], "events": []}

    checklist = prop.get("verification_checklist") or {}
    links = prop.get("verification_links") or {}
    photos_entry = checklist.get("photos_collected") or {}
    video_entry = checklist.get("video_collected") or {}
    posted_entry = checklist.get("posted_listed") or {}

    visits = await db.visits.find({"property_id": pid}).sort("created_at", -1).to_list(100)
    meetings = await db.meetings.find({"property_id": pid}).sort("created_at", -1).to_list(100)
    deals = await db.deals.find({"property_id": pid}).sort("created_at", -1).to_list(50)
    act_events = await db.activity_events.find({
        "entity_type": "property",
        "entity_id": pid,
        "event_type": {"$nin": ["property.viewed", "enquiry.viewed"]},
    }).sort("created_at", -1).to_list(200)

    milestones = [
        {
            "key": "created",
            "title": "1. Inventory Created",
            "completed": True,
            "actor_name": prop.get("created_by_name") or "Admin",
            "timestamp": prop.get("created_at").isoformat() if prop.get("created_at") else None,
            "details": f"{prop.get('property_type', '')} in {prop.get('society_name') or prop.get('location') or pid} • ₹{prop.get('expected_amount') or 0}",
        },
        {
            "key": "media",
            "title": "2. Photos & Live Video Collected + Media Links",
            "completed": bool(photos_entry.get("checked") and video_entry.get("checked")),
            "actor_name": video_entry.get("by_name") or photos_entry.get("by_name") or prop.get("verified_by_name") or "Pending",
            "timestamp": video_entry.get("at") or photos_entry.get("at"),
            "details": " | ".join(filter(None, [
                f"Photos: {'Yes' if photos_entry.get('checked') else 'No'}",
                f"Live Video: {'Yes' if video_entry.get('checked') else 'No'}",
                links.get("drive_link") and f"Drive: {links['drive_link']}",
                links.get("youtube_link") and f"YouTube: {links['youtube_link']}",
                links.get("instagram_link") and f"Instagram: {links['instagram_link']}",
            ])),
        },
        {
            "key": "posted",
            "title": "3. Posted / Listed (15-Day Urgent)",
            "completed": bool(posted_entry.get("checked") or prop.get("policy_task_status") == "COMPLETED"),
            "actor_name": posted_entry.get("by_name") or prop.get("policy_task_completed_by") or prop.get("policy_task_assigned_to") or "Pending",
            "timestamp": posted_entry.get("at") or (prop.get("policy_task_completed_at").isoformat() if prop.get("policy_task_completed_at") else None),
            "details": f"Task Status: {prop.get('policy_task_status') or ('Completed' if posted_entry.get('checked') else 'Pending')}",
        },
        {
            "key": "verification",
            "title": "4. Verification & Admin Review",
            "completed": bool(prop.get("is_verified")),
            "actor_name": prop.get("verified_by_name") or "Pending",
            "timestamp": prop.get("verified_at").isoformat() if prop.get("verified_at") else None,
            "details": (
                f"Reverted by Admin: {prop.get('verification_revert_reason')}"
                if prop.get("verification_revert_reason") and not prop.get("is_verified")
                else ("Verified & Admin Notified" if prop.get("is_verified") else "Awaiting Verification")
            ),
        },
        {
            "key": "visits",
            "title": f"5. Site Visits ({len(visits)})",
            "completed": len(visits) > 0,
            "actor_name": visits[-1].get("assigned_to_name") or visits[-1].get("scheduled_by_name") if visits else "None yet",
            "timestamp": visits[-1].get("scheduled_at").isoformat() if visits and visits[-1].get("scheduled_at") else None,
            "details": "; ".join(
                f"{v.get('visit_id')}: {v.get('status')} ({v.get('outcome') or v.get('remarks') or 'Scheduled'})"
                for v in visits
            ) or "No visits scheduled yet.",
        },
        {
            "key": "meetings",
            "title": f"6. Meetings & Token ({len(meetings)})",
            "completed": len(meetings) > 0,
            "actor_name": meetings[-1].get("completed_by_name") or meetings[-1].get("scheduled_by_name") if meetings else "None yet",
            "timestamp": meetings[-1].get("scheduled_at").isoformat() if meetings and meetings[-1].get("scheduled_at") else None,
            "details": "; ".join(
                f"{m.get('id')}: {m.get('status')} ({m.get('notes') or m.get('field_notes') or 'Scheduled'})"
                for m in meetings
            ) or "No meetings scheduled yet.",
        },
        {
            "key": "deals",
            "title": f"7. Deal Closing / Closed / Void ({len(deals)})",
            "completed": any(d.get("deal_stage") == "closed" for d in deals),
            "actor_name": deals[-1].get("responsible_executive_name") if deals else "None yet",
            "timestamp": deals[-1].get("updated_at").isoformat() if deals and deals[-1].get("updated_at") else None,
            "details": "; ".join(
                f"{d.get('deal_id')}: {str(d.get('deal_stage', '')).upper()}"
                for d in deals
            ) or "No deal initiated yet.",
        },
    ]

    events = [
        {
            "id": str(ev["_id"]),
            "action_label": build_action_label(ev.get("event_type", "")),
            "actor_name": ev.get("actor_name") or "Staff",
            "actor_role": ev.get("actor_role") or "user",
            "details": ev.get("details") or {},
            "timestamp": ev.get("created_at").isoformat() if ev.get("created_at") else None,
        }
        for ev in act_events
    ]

    return {
        "property": {
            "property_id": pid,
            "society_name": prop.get("society_name"),
            "unit_no": prop.get("unit_no"),
            "location": prop.get("location"),
            "owner_name": prop.get("owner_name"),
            "is_verified": bool(prop.get("is_verified")),
            "policy_plan": prop.get("policy_plan", "15_days"),
            "policy_agreement_signed": bool(prop.get("policy_agreement_signed")),
        },
        "milestones": milestones,
        "events": events,
    }


@router.delete("/{log_id}", summary="Delete an activity or audit log entry (Super Admin / Admin)")
async def delete_audit_log_entry(
    log_id: str,
    current_user: dict = Depends(require_roles(["super_admin", "admin"])),
):
    db = get_database()
    if not ObjectId.is_valid(log_id):
        raise HTTPException(status_code=400, detail="Invalid log ID")

    oid = ObjectId(log_id)
    res_ev = await db.activity_events.delete_one({"_id": oid})
    if res_ev.deleted_count > 0:
        return {"status": "deleted", "id": log_id}

    res_al = await db.audit_logs.delete_one({"_id": oid})
    if res_al.deleted_count > 0:
        return {"status": "deleted", "id": log_id}

    raise HTTPException(status_code=404, detail="Log entry not found")
