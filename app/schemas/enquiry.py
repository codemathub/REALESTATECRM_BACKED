from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


EnquiryStatus = Literal[
    "new",
    "contacted",
    "follow_up",
    "visit_scheduled",
    "meeting_scheduled",
    "negotiation",
    "closing",
    "fulfilled",
    "on_hold",
    "not_connected",
    "not_interested",
    "deal_closed",
    "aborted",
]


class EnquiryBase(BaseModel):
    customer_id: Optional[str] = Field(None, description="Optional legacy Customer ID (e.g. CUS00001)")
    customer_name: Optional[str] = Field(None, description="Client full name (required for standalone enquiry)")
    customer_phone: Optional[str] = Field(None, description="Client primary phone (required for standalone enquiry)")
    alternate_phone: Optional[str] = None
    whatsapp_phone: Optional[str] = None
    customer_type: Literal["tenant", "buyer"] = "tenant"
    transaction_type: Literal["rent", "sale"] = "rent"
    looking_for: Optional[str] = Field(None, description="e.g. 2 BHK, 3 BHK")
    configurations: List[str] = Field(default_factory=list)
    preferred_locations: List[str] = Field(default_factory=list)
    preferred_societies: List[str] = Field(default_factory=list)
    budget_min: float = Field(..., ge=0)
    budget_max: float = Field(..., ge=0)
    maintenance_preference: Optional[str] = "included"
    tenant_type: Optional[str] = "Family"
    furnishing: Optional[str] = None
    furnishing_preferences: List[str] = Field(default_factory=list)
    move_in_date: Optional[str] = None
    move_in_by: Optional[str] = None
    priority: Literal["immediate", "urgent", "flexible", "hot", "warm", "cold"] = "urgent"
    lead_source: Optional[str] = None
    lead_source_other: Optional[Dict[str, Optional[str]]] = None
    status: EnquiryStatus = "new"
    responsible_employee_id: Optional[str] = None
    notes: Optional[str] = None
    allow_customer_mobile: bool = True
    deal_closure_checklist: Optional[Dict[str, Any]] = None


class EnquiryCreate(EnquiryBase):
    pass


class EnquiryUpdate(BaseModel):
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    alternate_phone: Optional[str] = None
    whatsapp_phone: Optional[str] = None
    customer_type: Optional[Literal["tenant", "buyer"]] = None
    transaction_type: Optional[Literal["rent", "sale"]] = None
    looking_for: Optional[str] = None
    configurations: Optional[List[str]] = None
    preferred_locations: Optional[List[str]] = None
    preferred_societies: Optional[List[str]] = None
    budget_min: Optional[float] = Field(None, ge=0)
    budget_max: Optional[float] = Field(None, ge=0)
    maintenance_preference: Optional[str] = None
    tenant_type: Optional[str] = None
    furnishing: Optional[str] = None
    furnishing_preferences: Optional[List[str]] = None
    move_in_date: Optional[str] = None
    move_in_by: Optional[str] = None
    priority: Optional[Literal["immediate", "urgent", "flexible", "hot", "warm", "cold"]] = None
    lead_source: Optional[str] = None
    lead_source_other: Optional[Dict[str, Optional[str]]] = None
    status: Optional[EnquiryStatus] = None
    abort_reason: Optional[str] = None
    responsible_employee_id: Optional[str] = None
    notes: Optional[str] = None
    allow_customer_mobile: Optional[bool] = None
    deal_closure_checklist: Optional[Dict[str, Any]] = None


class EnquiryStatusChange(BaseModel):
    status: EnquiryStatus
    reason: Optional[str] = None
    notes: Optional[str] = None


class EnquiryResponse(EnquiryBase):
    id: str
    enquiry_id: str = Field(..., description="e.g. ENQ00001")
    customer_id: Optional[str] = None
    customer_name: str
    has_active_meeting: bool = False
    active_meeting_count: int = 0
    customer_phone: str
    customer_phone_normalized: str
    customer_type: str
    abort_reason: Optional[str] = None
    responsible_employee_name: Optional[str] = None
    claimed_by: Optional[str] = None
    claimed_by_name: Optional[str] = None
    claimed_at: Optional[datetime] = None
    is_locked: bool = False
    reassigned_at: Optional[datetime] = None
    reassigned_from_name: Optional[str] = None
    last_followup_at: Optional[datetime] = None
    next_followup_at: Optional[datetime] = None
    created_by: str
    created_by_name: Optional[str] = None
    updated_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    archived_at: Optional[datetime] = None
    restored_at: Optional[datetime] = None


class EnquiryListResponse(BaseModel):
    items: List[EnquiryResponse]
    total: int
    page: int
    limit: int
    pages: int
