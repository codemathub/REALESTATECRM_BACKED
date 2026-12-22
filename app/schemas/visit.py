from datetime import datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, Field, field_validator
from backend.app.services.property_service import validate_real_mobile


class VisitCreate(BaseModel):
    enquiry_id: str = Field(..., description="Target Enquiry ID (e.g. ENQ00001)")
    property_id: str = Field(..., description="Target 8-char Property ID (e.g. ABCDE123) or 'OTHER'")
    scheduled_at: datetime = Field(..., description="Scheduled visit date and time")
    assigned_to: Optional[str] = Field(None, description="Directly assigned Executive / Field Sales User ID (optional)")
    visit_mode: Optional[Literal["assign", "self", "open"]] = Field("self", description="assign | self | open")
    external_property_label: Optional[str] = Field(None, max_length=250, description="Society/property label when property_id is OTHER")
    external_property_source: Optional[str] = Field(None, max_length=200, description="Where outside property is from (Broker/Portal/Owner)")
    external_property_id: Optional[str] = Field(None, max_length=100, description="Outside property ID/unit reference")
    external_property_details: Optional[str] = Field(None, max_length=1000, description="Full outside property details for Field Agent")
    external_owner_name: Optional[str] = Field(None, max_length=120, description="External property owner/contact name")
    external_owner_phone: Optional[str] = Field(None, max_length=20, description="External property owner/contact mobile")
    external_furnishing: Optional[str] = Field(None, max_length=30, description="Semi | Fully | Raw")
    notes: Optional[str] = Field(None, max_length=1000, description="Visit prep or client notes")
    allow_customer_mobile: bool = Field(True, description="Admin-only: allow field staff to view customer mobile")
    allow_owner_mobile: bool = Field(True, description="Admin-only: allow field staff to view owner mobile")
    allow_external_owner_mobile: bool = Field(True, description="Admin-only: allow field staff to view outside property owner mobile")

    @field_validator("external_owner_phone")
    @classmethod
    def validate_ext_owner_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validate_real_mobile(v, field_name="External owner mobile number")


class VisitComplete(BaseModel):
    outcome: Optional[str] = Field(None, max_length=200, description="Optional visit outcome (e.g. Liked property, Wants negotiation)")
    remarks: Optional[str] = Field(None, max_length=1000, description="Detailed completion remarks")


class VisitReschedule(BaseModel):
    new_scheduled_at: datetime = Field(..., description="Updated scheduled date and time")
    reason: str = Field(..., min_length=3, max_length=500, description="Mandatory reason for rescheduling")
    did_not_happen: bool = Field(False, description="True if visit did not happen / no-show / cancelled on-site")


class VisitCancel(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500, description="Mandatory reason for cancellation")


class VisitReassign(BaseModel):
    new_assigned_to: str = Field(..., description="Executive user ID to reassign visit to")


class VisitMobileVisibilityUpdate(BaseModel):
    allow_customer_mobile: Optional[bool] = None
    allow_owner_mobile: Optional[bool] = None
    allow_external_owner_mobile: Optional[bool] = None


class VisitResponse(BaseModel):
    id: str
    visit_id: str
    customer_id: Optional[str] = None
    customer_name: str
    customer_phone: str
    enquiry_id: str
    property_id: str
    property_society: str
    property_bhk: Optional[str] = None
    property_location: str
    property_amount: float
    property_transaction_type: str
    scheduled_at: datetime
    assigned_to: Optional[str] = None
    assigned_name: Optional[str] = None
    claim_status: Literal["direct_assigned", "unclaimed", "claimed"]
    claimed_by: Optional[str] = None
    claimed_by_name: Optional[str] = None
    claimed_at: Optional[datetime] = None
    status: Literal["scheduled", "confirmed", "in_progress", "completed", "rescheduled", "cancelled"]
    confirmed_at: Optional[datetime] = None
    visit_mode: Optional[str] = None
    external_property_label: Optional[str] = None
    external_property_source: Optional[str] = None
    external_property_id: Optional[str] = None
    external_property_details: Optional[str] = None
    external_owner_name: Optional[str] = None
    external_owner_phone: Optional[str] = None
    external_furnishing: Optional[str] = None
    owner_name: Optional[str] = None
    owner_phone: Optional[str] = None
    unit_number: Optional[str] = None
    furnishing: Optional[str] = None
    area_sqft: Optional[float] = None
    allow_customer_mobile: bool = True
    allow_owner_mobile: bool = True
    allow_external_owner_mobile: bool = True
    outcome: Optional[str] = None
    remarks: Optional[str] = None
    reschedule_reason: Optional[str] = None
    cancellation_reason: Optional[str] = None
    enquiry_status: Optional[str] = None
    has_active_meeting: bool = False
    created_by: str
    created_at: datetime
    updated_at: datetime


class VisitsListResponse(BaseModel):
    items: List[VisitResponse]
    total: int
    open_claims_count: int
    today_visits_count: int
